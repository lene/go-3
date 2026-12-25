# Cloud GPU training (training/go3d_training/cloud.py, `cloud-run`): only the global parts live
# here. The launcher finds the cheapest spot offer in any enabled region and creates the per-region
# security group `go3d-training` and the host's termination schedule itself; a host gets the
# training role through its instance profile, the schedule assumes the terminate role, and the
# launcher reads the two cost limits from SSM before every run.

locals {
  training_name             = "go3d-training${local.name_suffix}"
  training_terminate_name   = "go3d-training-terminate${local.name_suffix}"
  training_parameter_prefix = "/go3d${local.name_suffix}/training"
  # the tag of every training host, whose value is the run id (RUN_TAG in cloud.py)
  training_run_tag = "go3d-training-run"
  # the Auto Scaling groups of the runs with relaunches, in whatever region they are
  training_groups = "arn:aws:autoscaling:*:${data.aws_caller_identity.current.account_id}:autoScalingGroup:*"
  # the host mirrors the loop's unpublished state there, to resume an interrupted run
  training_state_prefix = "training/state/*"
  # the host writes the promoted generations of the training sizes, its log, the loop's state and
  # the engine it built for its commit, never the ledger
  training_put_prefixes = concat(
    [for size in var.training_sizes : "${size}/*"],
    ["training/logs/*", local.training_state_prefix, "training/engine/*"],
  )
}

data "aws_iam_policy_document" "training_assume_role" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "training" {
  name               = local.training_name
  assume_role_policy = data.aws_iam_policy_document.training_assume_role.json
  description        = "cloud-run training hosts: the model bucket and SSM Session Manager"

  tags = {
    Name = local.training_name
  }
}

# The host pulls the promoted generations, publishes new ones (PublishModels, whose check of a
# missing key needs ListBucket to get 404 instead of 403), uploads its log and mirrors the loop's
# state, deleting there what the loop moved away, such as a rejected candidate. It cannot write
# the ledger of cloud-run's reservations, whatever commit it runs.
data "aws_iam_policy_document" "training_models" {
  statement {
    sid       = "ListModelBucket"
    actions   = ["s3:ListBucket"]
    resources = [aws_s3_bucket.models.arn]
  }

  statement {
    sid       = "ReadModelObjects"
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.models.arn}/*"]
  }

  statement {
    sid       = "WriteGenerationsAndLogs"
    actions   = ["s3:PutObject"]
    resources = [for prefix in local.training_put_prefixes : "${aws_s3_bucket.models.arn}/${prefix}"]
  }

  statement {
    sid       = "DeleteTrainingState"
    actions   = ["s3:DeleteObject"]
    resources = ["${aws_s3_bucket.models.arn}/${local.training_state_prefix}"]
  }

  # the size's public status, on every upload of the log (status.tf); not the page itself
  statement {
    sid       = "WriteStatus"
    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.status.arn}/${local.status_prefix}/*.json"]
  }

  # the host that ends a run also takes the run's Auto Scaling group to 0 hosts, which would
  # start the next host otherwise
  statement {
    sid       = "EndTrainingGroups"
    actions   = ["autoscaling:TerminateInstanceInAutoScalingGroup"]
    resources = [local.training_groups]

    condition {
      test     = "Null"
      variable = "aws:ResourceTag/${local.training_run_tag}"
      values   = ["false"]
    }
  }
}

resource "aws_iam_role_policy" "training_models" {
  name   = "go3d-training-models"
  role   = aws_iam_role.training.id
  policy = data.aws_iam_policy_document.training_models.json
}

# a shell on the host without an SSH key or an open port
resource "aws_iam_role_policy_attachment" "training_ssm" {
  role       = aws_iam_role.training.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

resource "aws_iam_instance_profile" "training" {
  name = local.training_name
  role = aws_iam_role.training.name

  tags = {
    Name = local.training_name
  }
}

resource "aws_ssm_parameter" "training_run_limit" {
  name        = "${local.training_parameter_prefix}/run-limit-usd"
  description = "cloud-run refuses a run that reserves more (hours times the spot max price), in USD"
  type        = "String"
  value       = tostring(var.training_run_limit_usd)
}

resource "aws_ssm_parameter" "training_month_limit" {
  name        = "${local.training_parameter_prefix}/month-limit-usd"
  description = "cloud-run refuses a run that takes the month's reservations over this, in USD"
  type        = "String"
  value       = tostring(var.training_month_limit_usd)

  # the training dashboard edits the limit (Month panel): an apply keeps the value it set
  lifecycle {
    ignore_changes = [value]
  }
}

# The one-time EventBridge Scheduler schedule that cloud-run creates with each host terminates it
# 10 minutes after its deadline, whatever happens on the host: it may terminate training hosts
# only, those with the run tag. The schedule of a run with relaunches deletes its Auto Scaling
# group, and with it the host, likewise only one with the run tag.
data "aws_iam_policy_document" "training_terminate_assume_role" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["scheduler.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [data.aws_caller_identity.current.account_id]
    }
  }
}

resource "aws_iam_role" "training_terminate" {
  name               = local.training_terminate_name
  assume_role_policy = data.aws_iam_policy_document.training_terminate_assume_role.json
  description        = "EventBridge Scheduler: terminates cloud-run training hosts after their deadline"

  tags = {
    Name = local.training_terminate_name
  }
}

data "aws_iam_policy_document" "training_terminate" {
  statement {
    sid       = "TerminateTrainingHosts"
    actions   = ["ec2:TerminateInstances"]
    resources = ["arn:aws:ec2:*:${data.aws_caller_identity.current.account_id}:instance/*"]

    condition {
      test     = "Null"
      variable = "aws:ResourceTag/${local.training_run_tag}"
      values   = ["false"]
    }
  }

  statement {
    sid       = "DeleteTrainingGroups"
    actions   = ["autoscaling:DeleteAutoScalingGroup"]
    resources = [local.training_groups]

    condition {
      test     = "Null"
      variable = "aws:ResourceTag/${local.training_run_tag}"
      values   = ["false"]
    }
  }
}

resource "aws_iam_role_policy" "training_terminate" {
  name   = "go3d-training-terminate"
  role   = aws_iam_role.training_terminate.id
  policy = data.aws_iam_policy_document.training_terminate.json
}
