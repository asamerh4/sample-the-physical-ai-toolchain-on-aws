# Inputs of the job-shape renderer. The calling module (eks-front-door) validates every value; this module only
# turns them into the two admission policies and their bindings.

variable "namespace" {
  description = "The one namespace the policies act on (the front door's job namespace)."
  type        = string
}

variable "submitter_group" {
  description = "Kubernetes group of EDH's controller role, from its EKS access entry. Only this group's Jobs are completed, and only this group may create Jobs in the namespace."
  type        = string
}

variable "service_account_name" {
  description = "Service account that every job pod runs as."
  type        = string
}

variable "priority_class_name" {
  description = "Priority class of every job pod."
  type        = string
}

variable "edh_cluster_ids" {
  description = "EDH cluster ids whose Jobs this namespace serves (EDH writes its id into the label edh_ClusterId)."
  type        = list(string)
}

variable "region" {
  description = "AWS Region written into AWS_REGION and AWS_DEFAULT_REGION of every job (pods cannot reach the instance metadata service)."
  type        = string
}

variable "pools" {
  description = "Node pools jobs may run on: pool name to the instance types of the pool."
  type        = map(list(string))
}

variable "profiles" {
  description = "Job profiles, keyed by profile id. Same type as the eks-front-door variable of the same name, after its defaults."
  type = map(object({
    image              = string
    tag_uri            = optional(string)
    gpus               = number
    cpu                = number
    memory_gib         = number
    shm_mib            = optional(number, 2048)
    scratch_gib        = optional(number, 0)
    pool               = optional(string, "gpu")
    max_runtime_s      = number
    default_runtime_s  = optional(number)
    startup_s          = optional(number, 600)
    args               = optional(list(string), [])
    command            = optional(list(string), [])
    allow_command      = optional(bool, false)
    allowed_env        = optional(list(string), [])
    allow_unlisted_env = optional(bool, false)
    constants          = optional(map(string), {})
    env_defaults       = optional(map(string), {})
    outputs_env        = optional(map(string))
  }))
}

variable "limits" {
  description = "Per-job bounds that apply to every profile: max_cpu (vCPUs) and max_memory_gib."
  type = object({
    max_cpu        = number
    max_memory_gib = number
  })
}

variable "max_job_seconds" {
  description = "Upper bound of a Job's activeDeadlineSeconds."
  type        = number
}

variable "job_ttl_seconds" {
  description = "ttlSecondsAfterFinished of every Job: how long a finished Job stays listed."
  type        = number
}

variable "outputs" {
  description = "Where jobs write: the bucket and the key prefix under which each profile writes <prefix><profile>/<job name>/."
  type = object({
    bucket = string
    prefix = string
  })
}
