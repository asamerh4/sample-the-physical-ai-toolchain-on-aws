# =============================================================================
# A throwaway "laptop" for the newcomer journey: a bare Ubuntu 24.04 EC2 instance that plays a new user's computer.
#
# No inbound rules: run.sh reaches it only through AWS Systems Manager. IMDSv2 only, encrypted disk. Its role can do
# two things: register with Systems Manager, and read the one secret that holds the test user's EDH token (the
# journey passes the token to `pai edh login --token-stdin`, as a user pastes a token created on the portal, and the
# CLI then runs with AWS credentials switched off). Nothing else in the account is reachable with it.
# run.sh applies and destroys this root; its state stays in this folder (git-ignored).
# =============================================================================

provider "aws" {
  region = var.aws_region
  default_tags {
    tags = { Purpose = "pai-edh-newcomer-test", ManagedBy = "terraform" }
  }
}

data "aws_partition" "current" {}

data "aws_subnet" "laptop" {
  id = var.subnet_id
}

data "aws_ssm_parameter" "ubuntu" {
  name = "/aws/service/canonical/ubuntu/server/24.04/stable/current/amd64/hvm/ebs-gp3/ami-id"
}

resource "aws_iam_role" "laptop" {
  name = "${var.name_prefix}-laptop"
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Principal = { Service = "ec2.amazonaws.com" }, Action = "sts:AssumeRole" }]
  })
}

resource "aws_iam_role_policy_attachment" "ssm" {
  role       = aws_iam_role.laptop.name
  policy_arn = "arn:${data.aws_partition.current.partition}:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

resource "aws_iam_role_policy" "token" {
  name = "read-the-test-token"
  role = aws_iam_role.laptop.id
  policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Action = "secretsmanager:GetSecretValue", Resource = var.edh_token_secret_arn }]
  })
}

resource "aws_iam_instance_profile" "laptop" {
  name = "${var.name_prefix}-laptop"
  role = aws_iam_role.laptop.name
}

resource "aws_security_group" "laptop" {
  name        = "${var.name_prefix}-laptop"
  description = "Newcomer test laptop: no inbound; outbound for packages, GitHub, EDH and AWS"
  vpc_id      = data.aws_subnet.laptop.vpc_id

  egress {
    description = "All outbound: Ubuntu packages, GitHub, PyPI, the EDH portal and AWS"
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

resource "aws_instance" "laptop" {
  ami                         = data.aws_ssm_parameter.ubuntu.value
  instance_type               = var.instance_type
  subnet_id                   = var.subnet_id
  vpc_security_group_ids      = [aws_security_group.laptop.id]
  iam_instance_profile        = aws_iam_instance_profile.laptop.name
  associate_public_ip_address = false

  metadata_options {
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
  }

  root_block_device {
    volume_size = 30
    volume_type = "gp3"
    encrypted   = true
  }

  tags = { Name = "${var.name_prefix}-laptop" }

  depends_on = [aws_iam_role_policy_attachment.ssm, aws_iam_role_policy.token]
}
