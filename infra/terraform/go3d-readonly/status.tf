# The public training status page (training/go3d_training/status.py): status/index.html, this
# stack's static page, renders status/<size>.json, which each cloud training host writes on every
# upload of its log, and status/month.json, which the training dashboard writes, as does it the
# status of a size whose latest run is local. Its own bucket, named with a random suffix and
# without the account id, is public-read through its policy (GetObject only) and served over S3's
# HTTPS endpoint, with no website hosting and no CloudFront; the model bucket stays private. The
# training hosts may only put status/*.json, not the page; the dashboard writes with the
# operator's profile.

locals {
  status_prefix = "status"
  # the page's template, with the training sizes filled in
  status_page = templatefile("${path.module}/status/index.html", {
    training_sizes = jsonencode(var.training_sizes)
  })
}

resource "random_id" "status_bucket" {
  byte_length = 4
}

resource "aws_s3_bucket" "status" { # NOSONAR: public read is its purpose; no logging, versioning
  bucket = "go3d-status${local.name_suffix}-${random_id.status_bucket.hex}"
  # the JSON is rewritten by its writers, and the page by every apply
  force_destroy = true

  tags = {
    Name = "go3d-status${local.name_suffix}"
  }
}

resource "aws_s3_bucket_ownership_controls" "status" {
  bucket = aws_s3_bucket.status.id

  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

# public through the bucket policy alone: ACLs stay blocked
resource "aws_s3_bucket_public_access_block" "status" {
  bucket = aws_s3_bucket.status.id

  block_public_acls       = true
  block_public_policy     = false
  ignore_public_acls      = true
  restrict_public_buckets = false
}

data "aws_iam_policy_document" "status" {
  statement {
    sid       = "PublicReadStatus"
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.status.arn}/${local.status_prefix}/*"]
    principals {
      type        = "*"
      identifiers = ["*"]
    }
  }

  statement {
    sid     = "DenyInsecureTransport"
    effect  = "Deny"
    actions = ["s3:*"]
    resources = [
      aws_s3_bucket.status.arn,
      "${aws_s3_bucket.status.arn}/*",
    ]
    principals {
      type        = "*"
      identifiers = ["*"]
    }
    condition {
      test     = "Bool"
      variable = "aws:SecureTransport"
      values   = ["false"]
    }
  }
}

resource "aws_s3_bucket_policy" "status" {
  bucket = aws_s3_bucket.status.id
  policy = data.aws_iam_policy_document.status.json

  depends_on = [aws_s3_bucket_public_access_block.status]
}

resource "aws_s3_bucket_server_side_encryption_configuration" "status" {
  bucket = aws_s3_bucket.status.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }

    bucket_key_enabled = true
  }
}

resource "aws_s3_object" "status_page" {
  bucket        = aws_s3_bucket.status.id
  key           = "${local.status_prefix}/index.html"
  content       = local.status_page
  etag          = md5(local.status_page)
  content_type  = "text/html; charset=utf-8"
  cache_control = "no-cache"

  depends_on = [aws_s3_bucket_ownership_controls.status]
}

# cloud-run passes the bucket to each host, and the dashboard reads it to write the status
resource "aws_ssm_parameter" "training_status_bucket" {
  name        = "${local.training_parameter_prefix}/status-bucket"
  description = "The bucket of the public training status page, which hosts and the dashboard write"
  type        = "String"
  value       = aws_s3_bucket.status.bucket
}
