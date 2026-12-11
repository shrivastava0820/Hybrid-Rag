output "public_ip" {
  description = "Elastic IP: point your domain's A record here."
  value       = aws_eip.app.public_ip
}

output "instance_id" {
  description = "Set as GitHub variable EC2_INSTANCE_ID."
  value       = aws_instance.app.id
}

output "ecr_repository" {
  description = "Set as GitHub variable ECR_REPOSITORY."
  value       = aws_ecr_repository.api.name
}

output "ecr_registry" {
  value = local.ecr_registry
}

output "github_deploy_role_arn" {
  description = "Set as GitHub variable AWS_DEPLOY_ROLE_ARN."
  value       = aws_iam_role.github_deploy.arn
}

output "ssm_session_command" {
  value = "aws ssm start-session --target ${aws_instance.app.id} --region ${var.region}"
}
