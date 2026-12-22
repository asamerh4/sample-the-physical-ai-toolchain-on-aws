output "mutating_policy" {
  description = "The MutatingAdmissionPolicy object (admissionregistration.k8s.io/v1)."
  value       = local.mutating_policy
}

output "mutating_binding" {
  description = "The MutatingAdmissionPolicyBinding object."
  value       = local.mutating_binding
}

output "validating_policy" {
  description = "The ValidatingAdmissionPolicy object (admissionregistration.k8s.io/v1)."
  value       = local.validating_policy
}

output "validating_binding" {
  description = "The ValidatingAdmissionPolicyBinding object."
  value       = local.validating_binding
}

output "profiles" {
  description = "The profile data the policies carry, as rendered (canonical quantities, outputs as parts)."
  value       = local.profiles
}

output "write_prefixes" {
  description = "Key prefix under which each profile writes its outputs: <outputs prefix><profile>/."
  value       = { for id in keys(var.profiles) : id => "${var.outputs.prefix}${id}/" }
}

output "managed_env_names" {
  description = "Environment names the mutating policy writes into every job, besides each profile's constants and outputs."
  value       = local.base_managed_names
}
