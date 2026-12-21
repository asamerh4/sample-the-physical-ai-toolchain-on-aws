output "instance_id" {
  description = "The laptop, reachable only through Systems Manager."
  value       = aws_instance.laptop.id
}
