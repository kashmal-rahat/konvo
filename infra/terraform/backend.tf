# Remote state is stored in a versioned GCS bucket in the single GCP project.
# Pass bucket/prefix via gitignored backend.hcl:
#   terraform init -backend-config=backend.hcl
terraform {
  backend "gcs" {}
}

