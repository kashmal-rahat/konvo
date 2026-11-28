# Networking module (Revision 5 / ADR-010):
# VPC + /24 subnet for Cloud Run Direct VPC egress (PRIVATE_RANGES_ONLY) used ONLY
# to reach private-IP Cloud SQL via Private Services Access.
# No Cloud DNS private zone for run.app and no Private Google Access dependency.

variable "project_id" {
  type = string
}

variable "gcp_region" {
  type = string
}

resource "google_compute_network" "riverbend" {
  project                         = var.project_id
  name                            = "riverbend-vpc"
  auto_create_subnetworks         = false
  delete_default_routes_on_create = false
}

resource "google_compute_subnetwork" "cloud_run_egress" {
  project                  = var.project_id
  name                     = "riverbend-run-egress"
  region                   = var.gcp_region
  network                  = google_compute_network.riverbend.id
  ip_cidr_range            = "10.20.0.0/24"
  private_ip_google_access = false

  log_config {
    aggregation_interval = "INTERVAL_5_MIN"
    flow_sampling        = 0.5
    metadata             = "INCLUDE_ALL_METADATA"
  }
}

resource "google_compute_global_address" "private_services_range" {
  project       = var.project_id
  name          = "riverbend-sql-psa-range"
  purpose       = "VPC_PEERING"
  address_type  = "INTERNAL"
  prefix_length = 20
  network       = google_compute_network.riverbend.id
}

resource "google_service_networking_connection" "private_vpc_connection" {
  network                 = google_compute_network.riverbend.id
  service                 = "servicenetworking.googleapis.com"
  reserved_peering_ranges = [google_compute_global_address.private_services_range.name]
  deletion_policy         = "ABANDON"
}

output "network_id" {
  value = google_compute_network.riverbend.id
}

output "network_name" {
  value = google_compute_network.riverbend.name
}

output "network_self_link" {
  value = google_compute_network.riverbend.self_link
}

output "egress_subnet_id" {
  value = google_compute_subnetwork.cloud_run_egress.id
}

output "egress_subnet_name" {
  value = google_compute_subnetwork.cloud_run_egress.name
}

output "private_vpc_connection_id" {
  value = google_service_networking_connection.private_vpc_connection.id
}

