# =============================================================================
# Job-shape renderer: the MutatingAdmissionPolicy that completes the Job manifest EDH sends, and the
# ValidatingAdmissionPolicy that refuses every Job in the namespace that is not in the completed shape.
#
# EDH 26.11.0 asks for GPUs with a node selector `nvidia.com/gpu: "<N>"` that no node carries, and sends no GPU
# limit, toleration, service account, deadline, shared memory or output setting. The mutating policy turns EDH's
# Job into a runnable one: it resolves a job profile (PAI_EDH_PROFILE, otherwise the one profile whose image the Job
# names), and only when the image and the GPU count match that profile it writes the complete pod shape. In every
# other case it changes nothing, and the validating policy refuses the Job with a message that says what to change.
# The validating policy is the fail-closed half: it applies to every creator and also refuses Jobs that were not
# completed, so an EDH release that changes its manifest makes jobs fail visibly instead of running unshaped.
#
# Both policies are native Kubernetes admission (CEL, in-process in the API server, no webhook): the
# MutatingAdmissionPolicy API is stable and enabled from Kubernetes 1.36. The CEL refers only to the Job being
# created and the request's authenticated user; the group comes from EDH's EKS access entry, which IAM backs.
# =============================================================================

locals {
  # Environment names the mutating policy writes itself. A user value of any of them is dropped.
  base_managed_names = ["AWS_REGION", "AWS_DEFAULT_REGION", "PAI_EDH_PROFILE", "PAI_BACKEND", "PAI_EDH_JOB", "PAI_EDH_OWNER", "PAI_EDH_JOB_UID"]
  # Environment name a user may always set: the run time asked for (capped by the profile).
  base_user_names = ["PAI_EDH_TIMEOUT_SECONDS"]

  default_outputs_env = {
    CHECKPOINT_BUCKET = "{outputs.bucket}"
    CHECKPOINT_PREFIX = "{outputs.prefix}"
  }

  # Output templates with the deploy-time placeholders resolved; {job.name} stays until admission time.
  output_templates = {
    for id, p in var.profiles : id => {
      for name, t in(p.outputs_env == null ? local.default_outputs_env : p.outputs_env) : name => replace(replace(replace(t,
        "{outputs.uri}", "s3://${var.outputs.bucket}/${var.outputs.prefix}${id}/{job.name}"),
        "{outputs.prefix}", "${var.outputs.prefix}${id}/{job.name}"),
      "{outputs.bucket}", var.outputs.bucket)
    }
  }

  # The data each policy carries per profile. Quantities are rendered in Kubernetes' canonical form.
  profiles = {
    for id, p in var.profiles : id => {
      image             = p.image
      tag_uri           = p.tag_uri == null ? "" : p.tag_uri
      gpus              = p.gpus
      cpu               = tostring(p.cpu)
      memory            = "${p.memory_gib}Gi"
      shm               = p.shm_mib % 1024 == 0 ? "${floor(p.shm_mib / 1024)}Gi" : "${p.shm_mib}Mi"
      scratch           = p.scratch_gib > 0 ? "${p.scratch_gib}Gi" : ""
      pool              = p.pool
      max_runtime_s     = p.max_runtime_s
      default_runtime_s = p.default_runtime_s == null ? p.max_runtime_s : p.default_runtime_s
      startup_s         = p.startup_s
      args              = p.args
      command           = p.command
      allow_command     = p.allow_command
      # The names the policy handles itself are dropped from the user's list, so they cannot be listed twice.
      allowed_env        = sort(setsubtract(distinct(concat(p.allowed_env, keys(p.env_defaults))), concat(local.base_managed_names, local.base_user_names)))
      allow_unlisted_env = p.allow_unlisted_env
      constants          = [for k in sort(keys(p.constants)) : { name = k, value = p.constants[k] }]
      # Defaults a user may override: added only when the Job does not set the name.
      env_defaults = [for k in sort(keys(p.env_defaults)) : { name = k, value = p.env_defaults[k] }]
      # Each value is a list of parts; the part "{job.name}" becomes the Job's name at admission time.
      outputs = [
        for k in sort(keys(local.output_templates[id])) : {
          name  = k
          parts = [for s in flatten([for i, seg in split("{job.name}", local.output_templates[id][k]) : i == 0 ? [seg] : ["{job.name}", seg]]) : s if s != ""]
        }
      ]
    }
  }

  # CEL literals. JSON is CEL syntax for these values, but the API server's CEL accepts only map and list literals
  # whose values all have one type. A profile mixes strings, integers, booleans and lists (and so does an output),
  # so each of their fields is wrapped in dyn(); the expressions below convert with string() or int() where a
  # literal needs one type. Constants and environment defaults are uniform ({name, value} strings) already.
  cel_outputs = {
    for id, p in local.profiles : id => format("[%s]", join(", ", [
      for o in p.outputs : format("{\"name\": dyn(%s), \"parts\": dyn(%s)}", jsonencode(o.name), jsonencode(o.parts))
    ]))
  }
  cel_profiles = format("{%s}", join(", ", [
    for id in sort(keys(local.profiles)) : format("%s: {%s}", jsonencode(id), join(", ", [
      for k in sort(keys(local.profiles[id])) : format("%s: dyn(%s)", jsonencode(k), k == "outputs" ? local.cel_outputs[id] : jsonencode(local.profiles[id][k]))
    ]))
  ]))
  cel_profile_ids = jsonencode(sort(keys(var.profiles)))
  cel_pools       = jsonencode({ for k, v in var.pools : k => sort(v) })
  cel_cluster_ids = jsonencode(sort(var.edh_cluster_ids))
  cel_group       = jsonencode(var.submitter_group)
  cel_sa          = jsonencode(var.service_account_name)
  cel_priority    = jsonencode(var.priority_class_name)
  cel_region      = jsonencode(var.region)
  cel_uid_path    = jsonencode("metadata.labels['batch.kubernetes.io/controller-uid']")

  labels = {
    "app.kubernetes.io/managed-by" = "terraform"
    "app.kubernetes.io/part-of"    = "pai-edh-front-door"
  }
  annotations = { "pai.edh/namespace" = var.namespace }

  match_constraints = {
    namespaceSelector = { matchLabels = { "kubernetes.io/metadata.name" = var.namespace } }
    resourceRules = [{
      apiGroups   = ["batch"]
      apiVersions = ["v1"]
      operations  = ["CREATE"]
      resources   = ["jobs"]
    }]
  }

  # Variables both policies use to resolve the job profile. Each may refer only to the ones before it.
  common_variables = [
    { name = "profiles", expression = local.cel_profiles },
    { name = "profileIds", expression = local.cel_profile_ids },
    { name = "pools", expression = local.cel_pools },
    { name = "pod", expression = "object.spec.template.spec" },
    { name = "container", expression = "variables.pod.containers[0]" },
    { name = "env", expression = "has(variables.container.env) ? variables.container.env : []" },
    { name = "image", expression = "has(variables.container.image) ? variables.container.image : ''" },
    { name = "named", expression = "variables.env.filter(e, e.name == 'PAI_EDH_PROFILE' && has(e.value)).map(e, e.value)" },
    { name = "byImage", expression = "variables.image == '' ? [] : variables.profileIds.filter(p, variables.profiles[p].image == variables.image || variables.profiles[p].tag_uri == variables.image)" },
    { name = "profileId", expression = "size(variables.named) > 0 ? variables.named[size(variables.named) - 1] : (size(variables.byImage) == 1 ? variables.byImage[0] : '')" },
    { name = "known", expression = "variables.profileId in variables.profiles" },
    { name = "profile", expression = "variables.profiles[variables.profileId]" },
    { name = "selector", expression = "has(variables.pod.nodeSelector) ? variables.pod.nodeSelector : {}" },
    { name = "jobName", expression = "has(object.metadata.name) ? object.metadata.name : ''" },
    { name = "managedNames", expression = "${jsonencode(local.base_managed_names)} + variables.profile.constants.map(c, c.name) + variables.profile.outputs.map(o, o.name)" },
    { name = "userAllowed", expression = "${jsonencode(local.base_user_names)} + variables.profile.allowed_env" },
  ]

  # --------------------------------------------------------------------------------------- mutating policy

  mutating_variables = [
    { name = "gpuText", expression = "'nvidia.com/gpu' in variables.selector ? variables.selector['nvidia.com/gpu'] : '0'" },
    { name = "gpus", expression = "variables.gpuText.matches('^[0-9]{1,2}$') ? int(variables.gpuText) : -1" },
    { name = "imageOk", expression = "variables.known && (variables.image == variables.profile.image || (variables.profile.tag_uri != '' && variables.image == variables.profile.tag_uri))" },
    { name = "apply", expression = "variables.imageOk && variables.gpus == variables.profile.gpus" },
    { name = "owner", expression = "object.metadata.labels['edh_JobOwner']" },
    { name = "clusterId", expression = "object.metadata.labels['edh_ClusterId']" },
    { name = "limitsIn", expression = "has(variables.container.resources) && has(variables.container.resources.limits) ? variables.container.resources.limits : {}" },
    # EDH's form defaults are cpu 1 and memory 1 GB, sent as "1.0" and "1024Mi" and stored canonically as 1 and 1Gi,
    # so they are compared as quantities. A Job that keeps them gets the profile's shape; explicit values are kept.
    { name = "edhDefault", expression = "'cpu' in variables.limitsIn && 'memory' in variables.limitsIn && quantity(string(variables.limitsIn['cpu'])).compareTo(quantity('1')) == 0 && quantity(string(variables.limitsIn['memory'])).compareTo(quantity('1Gi')) == 0" },
    { name = "cpu", expression = "variables.edhDefault || !('cpu' in variables.limitsIn) ? string(variables.profile.cpu) : string(variables.limitsIn['cpu'])" },
    { name = "memory", expression = "variables.edhDefault || !('memory' in variables.limitsIn) ? string(variables.profile.memory) : string(variables.limitsIn['memory'])" },
    { name = "quantities", expression = "variables.profile.scratch != '' ? {'cpu': variables.cpu, 'memory': variables.memory, 'nvidia.com/gpu': string(variables.gpus), 'ephemeral-storage': string(variables.profile.scratch)} : {'cpu': variables.cpu, 'memory': variables.memory, 'nvidia.com/gpu': string(variables.gpus)}" },
    # Patch values are plain CEL maps and lists, which JSON patches accept as values.
    { name = "resources", expression = "{'requests': variables.quantities, 'limits': variables.quantities}" },
    # The pool selector keeps an instance type EDH sent; the validating policy refuses one that is not in the pool.
    { name = "newSelector", expression = "'node.kubernetes.io/instance-type' in variables.selector ? {'pai.edh/pool': string(variables.profile.pool), 'node.kubernetes.io/instance-type': string(variables.selector['node.kubernetes.io/instance-type'])} : {'pai.edh/pool': string(variables.profile.pool)}" },
    { name = "tolerations", expression = "[{'key': 'nvidia.com/gpu', 'operator': 'Exists', 'effect': 'NoSchedule'}, {'key': 'pai.edh/dedicated', 'operator': 'Equal', 'value': 'true', 'effect': 'NoSchedule'}]" },
    { name = "volumes", expression = "[{'name': dyn('dshm'), 'emptyDir': dyn({'medium': 'Memory', 'sizeLimit': string(variables.profile.shm)})}] + (variables.profile.scratch != '' ? [{'name': dyn('scratch'), 'emptyDir': dyn({'sizeLimit': string(variables.profile.scratch)})}] : [])" },
    { name = "mounts", expression = "[{'name': 'dshm', 'mountPath': '/dev/shm'}] + (variables.profile.scratch != '' ? [{'name': 'scratch', 'mountPath': '/scratch'}] : [])" },
    { name = "timeouts", expression = "variables.env.filter(e, e.name == 'PAI_EDH_TIMEOUT_SECONDS' && has(e.value) && e.value.matches('^[0-9]{2,6}$')).map(e, int(e.value))" },
    { name = "runtime", expression = "size(variables.timeouts) > 0 ? variables.timeouts[size(variables.timeouts) - 1] : int(variables.profile.default_runtime_s)" },
    { name = "deadline", expression = "(variables.runtime < int(variables.profile.max_runtime_s) ? variables.runtime : int(variables.profile.max_runtime_s)) + int(variables.profile.startup_s)" },
    # User entries are kept unless the policy writes the name or the name has a reserved prefix (AWS_, NVIDIA_, PAI_)
    # without being allowed; the policy's own entries follow, so they are the only ones of their names. Kept entries
    # keep their valueFrom, so the validating policy can refuse references.
    {
      name       = "userEnv"
      expression = <<-CEL
        variables.env.filter(e, !(e.name in variables.managedNames) && (e.name in variables.userAllowed || !(e.name.startsWith('AWS_') || e.name.startsWith('NVIDIA_') || e.name.startsWith('PAI_'))))
          .map(e, has(e.valueFrom) ? {'name': dyn(e.name), 'valueFrom': dyn(e.valueFrom)} : (has(e.value) ? {'name': dyn(e.name), 'value': dyn(e.value)} : {'name': dyn(e.name)}))
      CEL
    },
    {
      name       = "policyEnv"
      expression = <<-CEL
        variables.profile.constants.map(c, {'name': dyn(c.name), 'value': dyn(c.value)}) +
        variables.profile.env_defaults.filter(d, !variables.env.exists(e, e.name == d.name)).map(d, {'name': dyn(d.name), 'value': dyn(d.value)}) + [
          {'name': dyn('AWS_REGION'), 'value': dyn(${local.cel_region})},
          {'name': dyn('AWS_DEFAULT_REGION'), 'value': dyn(${local.cel_region})},
          {'name': dyn('PAI_EDH_PROFILE'), 'value': dyn(variables.profileId)},
          {'name': dyn('PAI_BACKEND'), 'value': dyn('eks')},
          {'name': dyn('PAI_EDH_JOB'), 'value': dyn(variables.jobName)},
          {'name': dyn('PAI_EDH_OWNER'), 'value': dyn(variables.owner)},
          {'name': dyn('PAI_EDH_JOB_UID'), 'valueFrom': dyn({'fieldRef': {'apiVersion': 'v1', 'fieldPath': ${local.cel_uid_path}}})}
        ] + variables.profile.outputs.map(o, {'name': dyn(o.name), 'value': dyn(o.parts.map(p, p == '{job.name}' ? variables.jobName : p).join(''))})
      CEL
    },
    { name = "securityContext", expression = "{'allowPrivilegeEscalation': dyn(false), 'seccompProfile': dyn({'type': 'RuntimeDefault'})}" },
    # Retries only after a disruption (node loss, preemption); any non-zero exit fails the Job, so a broken job
    # does not pay for repeated GPU cold starts. A Job with a pod failure policy must replace pods only once they
    # have failed: the API server defaulted podReplacementPolicy to TerminatingOrFailed before this mutation, so the
    # mutation sets Failed with the policy (otherwise Kubernetes refuses the Job).
    { name = "podFailurePolicy", expression = "{'rules': [{'action': dyn('Ignore'), 'onPodConditions': dyn([{'type': 'DisruptionTarget', 'status': 'True'}])}, {'action': dyn('FailJob'), 'onExitCodes': dyn({'operator': dyn('NotIn'), 'values': dyn([0])})}]}" },
    { name = "templateLabels", expression = "{'edh_JobOwner': string(variables.owner), 'edh_ClusterId': string(variables.clusterId), 'pai.edh/profile': string(variables.profileId)}" },
    # Patches as plain data ({path, value}; every one is an add): JSONPatch values and jsonpatch.escapeKey exist only
    # in the mutation itself, so the label key pai.edh/profile is written escaped (RFC 6901: '/' becomes '~1').
    {
      name       = "labelPatches"
      expression = <<-CEL
        has(object.spec.template.metadata) && has(object.spec.template.metadata.labels) ? [
          {'path': dyn('/spec/template/metadata/labels/edh_JobOwner'), 'value': dyn(variables.owner)},
          {'path': dyn('/spec/template/metadata/labels/edh_ClusterId'), 'value': dyn(variables.clusterId)},
          {'path': dyn('/spec/template/metadata/labels/pai.edh~1profile'), 'value': dyn(variables.profileId)}
        ] : (has(object.spec.template.metadata) ? [
          {'path': dyn('/spec/template/metadata/labels'), 'value': dyn(variables.templateLabels)}
        ] : [
          {'path': dyn('/spec/template/metadata'), 'value': dyn({'labels': variables.templateLabels})}
        ])
      CEL
    },
    {
      name       = "argPatches"
      expression = <<-CEL
        (!has(variables.container.args) && size(variables.profile.args) > 0 ? [{'path': dyn('/spec/template/spec/containers/0/args'), 'value': dyn(variables.profile.args)}] : []) +
        (!has(variables.container.command) && size(variables.profile.command) > 0 ? [{'path': dyn('/spec/template/spec/containers/0/command'), 'value': dyn(variables.profile.command)}] : [])
      CEL
    },
  ]

  cel_mutation = <<-CEL
    variables.apply ? [
      JSONPatch{op: 'add', path: '/spec/template/spec/containers/0/image', value: variables.profile.image},
      JSONPatch{op: 'add', path: '/spec/template/spec/nodeSelector', value: variables.newSelector},
      JSONPatch{op: 'add', path: '/spec/template/spec/tolerations', value: variables.tolerations},
      JSONPatch{op: 'add', path: '/spec/template/spec/serviceAccountName', value: ${local.cel_sa}},
      JSONPatch{op: 'add', path: '/spec/template/spec/automountServiceAccountToken', value: false},
      JSONPatch{op: 'add', path: '/spec/template/spec/priorityClassName', value: ${local.cel_priority}},
      JSONPatch{op: 'add', path: '/spec/template/spec/volumes', value: variables.volumes},
      JSONPatch{op: 'add', path: '/spec/template/spec/containers/0/volumeMounts', value: variables.mounts},
      JSONPatch{op: 'add', path: '/spec/template/spec/containers/0/resources', value: variables.resources},
      JSONPatch{op: 'add', path: '/spec/template/spec/containers/0/env', value: variables.userEnv + variables.policyEnv},
      JSONPatch{op: 'add', path: '/spec/template/spec/containers/0/securityContext', value: variables.securityContext},
      JSONPatch{op: 'add', path: '/spec/activeDeadlineSeconds', value: variables.deadline},
      JSONPatch{op: 'add', path: '/spec/backoffLimit', value: 1},
      JSONPatch{op: 'add', path: '/spec/podFailurePolicy', value: variables.podFailurePolicy},
      JSONPatch{op: 'add', path: '/spec/podReplacementPolicy', value: 'Failed'},
      JSONPatch{op: 'add', path: '/spec/ttlSecondsAfterFinished', value: ${var.job_ttl_seconds}}
    ] + (variables.argPatches + variables.labelPatches).map(p, JSONPatch{op: 'add', path: string(p.path), value: p.value}) : []
  CEL

  mutating_policy = {
    apiVersion = "admissionregistration.k8s.io/v1"
    kind       = "MutatingAdmissionPolicy"
    metadata   = { name = "pai-edh-job-shape", labels = local.labels, annotations = local.annotations }
    spec = {
      failurePolicy = "Fail"
      # No other mutation touches Jobs in this namespace, and a second run would add the environment twice.
      reinvocationPolicy = "Never"
      matchConstraints   = local.match_constraints
      matchConditions = [
        { name = "created-by-edh", expression = "has(request.userInfo.groups) && ${local.cel_group} in request.userInfo.groups" },
        { name = "edh-cluster-labels", expression = "has(object.metadata.labels) && 'edh_JobOwner' in object.metadata.labels && 'edh_ClusterId' in object.metadata.labels && object.metadata.labels['edh_ClusterId'] in ${local.cel_cluster_ids}" },
        { name = "one-container", expression = "has(object.spec.template.spec.containers) && size(object.spec.template.spec.containers) == 1" },
      ]
      variables = concat(local.common_variables, local.mutating_variables)
      mutations = [{ patchType = "JSONPatch", jsonPatch = { expression = local.cel_mutation } }]
    }
  }

  mutating_binding = {
    apiVersion = "admissionregistration.k8s.io/v1"
    kind       = "MutatingAdmissionPolicyBinding"
    metadata   = { name = "pai-edh-job-shape", labels = local.labels, annotations = local.annotations }
    spec       = { policyName = "pai-edh-job-shape" }
  }

  # ------------------------------------------------------------------------------------- validating policy

  validating_variables = [
    { name = "limitsOf", expression = "has(variables.container.resources) && has(variables.container.resources.limits) ? variables.container.resources.limits : {}" },
    { name = "gpuLimit", expression = "'nvidia.com/gpu' in variables.limitsOf ? (quantity(string(variables.limitsOf['nvidia.com/gpu'])).isInteger() ? quantity(string(variables.limitsOf['nvidia.com/gpu'])).asInteger() : -1) : 0" },
    { name = "memoryOk", expression = "'memory' in variables.limitsOf && quantity(string(variables.limitsOf['memory'])).compareTo(quantity(variables.profile.memory)) >= 0 && quantity(string(variables.limitsOf['memory'])).compareTo(quantity('${var.limits.max_memory_gib}Gi')) <= 0" },
    { name = "cpuOk", expression = "'cpu' in variables.limitsOf && quantity(string(variables.limitsOf['cpu'])).compareTo(quantity('${var.limits.max_cpu}')) <= 0" },
  ]

  # Ordered from the most specific advice to the general shape: the first refusal is what the user sees. Every check
  # that needs the profile passes when no profile resolved, because the profile check already refuses that Job.
  validations = [
    {
      expression = "has(request.userInfo.groups) && ${local.cel_group} in request.userInfo.groups"
      message    = "Only EDH creates Jobs in this namespace (Kubernetes group ${var.submitter_group})."
    },
    {
      expression = "has(object.metadata.labels) && 'edh_JobOwner' in object.metadata.labels && 'edh_ClusterId' in object.metadata.labels && object.metadata.labels['edh_ClusterId'] in ${local.cel_cluster_ids}"
      message    = "The Job does not carry the labels of an EDH cluster that this namespace serves."
    },
    {
      expression = "variables.jobName.matches('^[a-z0-9]([a-z0-9-]{0,49}[a-z0-9])?$')"
      message    = "Job names here have 1 to 51 characters: lowercase letters, digits and '-', starting and ending with a letter or digit (no dots)."
    },
    {
      expression        = "variables.known"
      message           = "No job profile of this cluster matches the Job. Set PAI_EDH_PROFILE, or choose the image of a profile."
      messageExpression = "size(variables.named) > 0 ? 'PAI_EDH_PROFILE=' + variables.named[size(variables.named) - 1] + ' is not a job profile of this cluster. Profiles: ' + variables.profileIds.join(', ') + '.' : (size(variables.byImage) > 1 ? 'This image serves several job profiles (' + variables.byImage.join(', ') + '): set PAI_EDH_PROFILE to one of them.' : 'The image is not the image of a job profile of this cluster. Profiles: ' + variables.profileIds.join(', ') + '.')"
    },
    {
      expression        = "!variables.known || variables.image == variables.profile.image || (variables.profile.tag_uri != '' && variables.image == variables.profile.tag_uri)"
      message           = "The image is not the image of the job profile."
      messageExpression = "'Job profile ' + variables.profileId + ' runs only ' + (variables.profile.tag_uri != '' ? variables.profile.tag_uri : variables.profile.image) + '. Choose that image, or set PAI_EDH_PROFILE to the profile of your image.'"
    },
    {
      expression        = "!variables.known || variables.gpuLimit == variables.profile.gpus"
      message           = "The GPU count does not match the job profile."
      messageExpression = "'Job profile ' + variables.profileId + ' needs ' + string(variables.profile.gpus) + ' GPU(s): set the GPU field of the EDH form to ' + string(variables.profile.gpus) + '.'"
    },
    {
      expression = "!('nvidia.com/gpu' in variables.selector)"
      message    = "GPUs must be requested as resource limits, and the job-shape policy did not complete this Job. Ask the PAI administrator."
    },
    {
      expression        = "!variables.known || ('pai.edh/pool' in variables.selector && variables.selector['pai.edh/pool'] == variables.profile.pool && variables.selector.all(k, k in ['pai.edh/pool', 'node.kubernetes.io/instance-type']))"
      message           = "Jobs run only on the EDH node pool of their profile."
      messageExpression = "'Jobs of profile ' + variables.profileId + ' run only on the EDH node pool ' + variables.profile.pool + '.'"
    },
    {
      expression        = "!variables.known || !('node.kubernetes.io/instance-type' in variables.selector) || variables.selector['node.kubernetes.io/instance-type'] in variables.pools[variables.profile.pool]"
      message           = "The instance type is not in the EDH node pool. Leave the instance type empty."
      messageExpression = "'Instance type ' + variables.selector['node.kubernetes.io/instance-type'] + ' is not in the EDH node pool ' + variables.profile.pool + ' (' + variables.pools[variables.profile.pool].join(', ') + '). Leave the instance type empty.'"
    },
    {
      expression = "!has(variables.pod.tolerations) || variables.pod.tolerations.all(t, has(t.key) && t.key in ['nvidia.com/gpu', 'pai.edh/dedicated'])"
      message    = "Only the tolerations of the EDH node pool are allowed."
    },
    {
      expression = "has(variables.pod.serviceAccountName) && variables.pod.serviceAccountName == ${local.cel_sa} && (!has(variables.pod.serviceAccount) || variables.pod.serviceAccount == ${local.cel_sa})"
      message    = "Jobs in this namespace run as the service account ${var.service_account_name} only."
    },
    {
      expression = "has(variables.pod.automountServiceAccountToken) && variables.pod.automountServiceAccountToken == false"
      message    = "Jobs in this namespace get no Kubernetes API token (automountServiceAccountToken: false)."
    },
    {
      expression = "has(variables.pod.priorityClassName) && variables.pod.priorityClassName == ${local.cel_priority}"
      message    = "Jobs in this namespace use the priority class ${var.priority_class_name}."
    },
    {
      expression = "size(variables.pod.containers) == 1 && !has(variables.pod.initContainers) && !has(variables.pod.ephemeralContainers)"
      message    = "Jobs here have exactly one container and no init or ephemeral containers."
    },
    {
      expression = "!has(variables.pod.nodeName) && (!has(variables.pod.schedulerName) || variables.pod.schedulerName == 'default-scheduler')"
      message    = "Jobs here are placed by the default scheduler: no nodeName and no other scheduler."
    },
    {
      expression        = "!variables.known || variables.profile.allow_command || ((has(variables.container.command) ? variables.container.command : []) == variables.profile.command && (has(variables.container.args) ? variables.container.args : []) == variables.profile.args)"
      message           = "Command and arguments are fixed for this job profile. Leave the command and argument overrides empty."
      messageExpression = "'Command and arguments are fixed for job profile ' + variables.profileId + '. Leave the command and argument overrides empty.'"
    },
    {
      expression = "!has(variables.container.envFrom) && variables.env.all(e, !has(e.valueFrom) || (e.name == 'PAI_EDH_JOB_UID' && has(e.valueFrom.fieldRef) && e.valueFrom.fieldRef.fieldPath == ${local.cel_uid_path}))"
      message    = "Environment values must be plain values: references to Secrets, ConfigMaps or fields are not allowed."
    },
    {
      expression        = "!variables.known || variables.profile.allow_unlisted_env || variables.env.all(e, e.name in variables.managedNames || e.name in variables.userAllowed)"
      message           = "The Job sets environment names that its job profile does not offer."
      messageExpression = "'Unknown environment names for job profile ' + variables.profileId + ': ' + variables.env.filter(e, !(e.name in variables.managedNames) && !(e.name in variables.userAllowed)).map(e, e.name).join(', ') + '. Allowed: ' + variables.userAllowed.join(', ') + '.'"
    },
    {
      expression = "!variables.known || (variables.managedNames.all(n, size(variables.env.filter(e, e.name == n)) == 1) && variables.userAllowed.all(n, size(variables.env.filter(e, e.name == n)) <= 1))"
      message    = "The job-shape policy did not complete the environment, or an environment name appears more than once."
    },
    {
      expression = "variables.env.all(e, e.name != 'PAI_EDH_TIMEOUT_SECONDS' || (has(e.value) && e.value.matches('^[0-9]{2,6}$') && int(e.value) >= 60))"
      message    = "PAI_EDH_TIMEOUT_SECONDS is a whole number of seconds, at least 60."
    },
    {
      expression = "variables.env.all(e, e.name != 'PAI_RUN_ID' || (has(e.value) && e.value == variables.jobName))"
      message    = "PAI_RUN_ID must equal the job name."
    },
    {
      expression = "!has(variables.pod.volumes) || variables.pod.volumes.all(v, has(v.emptyDir))"
      message    = "Only the policy's emptyDir volumes are allowed."
    },
    {
      expression        = "!variables.known || (variables.memoryOk && variables.cpuOk)"
      message           = "CPU or memory is outside the bounds of the job profile."
      messageExpression = "'Job profile ' + variables.profileId + ' needs memory from ' + variables.profile.memory + ' to ${var.limits.max_memory_gib}Gi and at most ${var.limits.max_cpu} CPUs. Leave CPUs and memory at the EDH form defaults to get the profile shape.'"
    },
    {
      expression = "has(object.spec.activeDeadlineSeconds) && object.spec.activeDeadlineSeconds <= ${var.max_job_seconds}"
      message    = "A deadline of at most ${var.max_job_seconds} seconds is required."
    },
  ]

  validating_policy = {
    apiVersion = "admissionregistration.k8s.io/v1"
    kind       = "ValidatingAdmissionPolicy"
    metadata   = { name = "pai-edh-job-guard", labels = local.labels, annotations = local.annotations }
    spec = {
      failurePolicy    = "Fail"
      matchConstraints = local.match_constraints
      variables        = concat(local.common_variables, local.validating_variables)
      # The default reason (Invalid, HTTP 422) is kept on purpose: with Forbidden (403) EDH would refresh its token
      # and retry once on every refusal.
      validations = local.validations
    }
  }

  validating_binding = {
    apiVersion = "admissionregistration.k8s.io/v1"
    kind       = "ValidatingAdmissionPolicyBinding"
    metadata   = { name = "pai-edh-job-guard", labels = local.labels, annotations = local.annotations }
    spec       = { policyName = "pai-edh-job-guard", validationActions = ["Deny"] }
  }
}
