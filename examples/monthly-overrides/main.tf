terraform {
  required_version = ">= 1.7"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = ">= 6.0"
    }
  }
}

locals {
  # Each amount is this person's total monthly allowance, renewed until removed.
  # Add users here while retaining the entries whose budgets should continue.
  bedrock_overrides = {
    "matthewy@xanadu.ai" = 5
    "alice@example.com"  = 10
  }
}

module "bedrock_spend_limit" {
  source = "../.."

  name    = "bedrock-spend-limit"
  regions = ["us-east-1", "us-west-2"]

  period          = "month"
  human_limit_usd = 2.5
  overrides       = local.bedrock_overrides

  # Replace this fallback with the prices for the models you allow.
  prices = {
    default = { input = 11, output = 55 }
  }

  # Invocation logging and the block-policy attachment must already be configured.
}
