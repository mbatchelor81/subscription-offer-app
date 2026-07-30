terraform {
  required_version = ">= 1.5"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.0"
    }
  }

  # Intentionally no remote backend: this root module *creates* the remote
  # state backend, so its own state is local and committed nowhere. It is
  # applied once and rarely changes; re-running it is a no-op.
}

provider "aws" {
  region = var.aws_region

  default_tags {
    tags = {
      Project     = var.project_name
      ManagedBy   = "terraform"
      Component   = "tf-state-backend"
      Environment = var.environment
    }
  }
}
