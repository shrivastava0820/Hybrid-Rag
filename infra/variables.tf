variable "region" {
  description = "AWS region to deploy into."
  type        = string
  default     = "us-east-1"
}

variable "project" {
  description = "Name prefix for all resources."
  type        = string
  default     = "hybrid-rag"
}

variable "instance_type" {
  description = "EC2 instance type. See docs/DEPLOY.md for the RAM measurements behind the default."
  type        = string
  default     = "t3.medium"
}

variable "root_volume_gb" {
  description = "Root EBS volume (gp3) size. Holds Docker images (~3 GB each for the API), Postgres and Qdrant data."
  type        = number
  default     = 30
}

variable "ssh_cidr" {
  description = "Your public IP in CIDR form (e.g. 203.0.113.7/32) for SSH on port 22. Empty = no SSH rule (use SSM Session Manager)."
  type        = string
  default     = ""

  validation {
    condition     = var.ssh_cidr == "" || can(cidrhost(var.ssh_cidr, 0))
    error_message = "ssh_cidr must be empty or a valid CIDR such as 203.0.113.7/32."
  }
}

variable "ssh_key_name" {
  description = "Existing EC2 key pair name for SSH. Empty = no key pair (SSM Session Manager only)."
  type        = string
  default     = ""
}

variable "github_repo" {
  description = "GitHub repository (owner/name) allowed to deploy via OIDC."
  type        = string
  default     = "shrivastava0820/Hybrid-Rag"
}

variable "github_environment" {
  description = "GitHub Actions environment the deploy jobs run in; the OIDC trust is scoped to it."
  type        = string
  default     = "production"
}

variable "create_github_oidc_provider" {
  description = "Create the GitHub OIDC identity provider. Set false if your account already has token.actions.githubusercontent.com."
  type        = bool
  default     = true
}

variable "ssm_prefix" {
  description = "SSM Parameter Store path holding the app's secrets and settings (created by you, not by Terraform)."
  type        = string
  default     = "/hybrid-rag/prod"
}
