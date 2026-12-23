locals {
  srv2_dns_records = {
    adguard_br = "adguard-br.${var.domain}"
    grafana_br = "grafana-br.${var.domain}"
  }

  srv2_access_apps = {
    adguard_br = { subdomain = "adguard-br.", service_name = "AdGuard Home (Brazil)" }
    grafana_br = { subdomain = "grafana-br.", service_name = "Grafana (Brazil)" }
  }
}

resource "random_id" "srv2_tunnel_secret" {
  byte_length = 32
}

resource "cloudflare_zero_trust_tunnel_cloudflared" "srv2" {
  account_id    = var.cloudflare_account_id
  name          = "homelab-srv2"
  tunnel_secret = random_id.srv2_tunnel_secret.b64_std
  config_src    = "cloudflare"
}

resource "cloudflare_zero_trust_tunnel_cloudflared_config" "srv2" {
  account_id = var.cloudflare_account_id
  tunnel_id  = cloudflare_zero_trust_tunnel_cloudflared.srv2.id

  config = {
    ingress = [
      {
        hostname = "adguard-br.${var.domain}"
        service  = "http://adguardhome:3000"
      },
      {
        hostname = "grafana-br.${var.domain}"
        service  = "http://grafana:3000"
      },
      {
        # catch-all rule (required by Cloudflare)
        service = "http_status:404"
      }
    ]
  }
}

resource "cloudflare_dns_record" "srv2_tunnel" {
  for_each = local.srv2_dns_records

  zone_id = var.cloudflare_zone_id
  name    = each.value
  type    = "CNAME"
  content = "${cloudflare_zero_trust_tunnel_cloudflared.srv2.id}.cfargotunnel.com"
  proxied = true
  ttl     = 1 # auto
}

resource "cloudflare_zero_trust_access_application" "srv2_apps" {
  for_each = local.srv2_access_apps

  account_id       = var.cloudflare_account_id
  name             = each.value.service_name
  domain           = "${each.value.subdomain}${var.domain}"
  type             = "self_hosted"
  session_duration = "24h"

  policies = [
    {
      name     = "Allow admin email OTP"
      decision = "allow"
      include = [
        {
          email = {
            email = var.admin_email
          }
        }
      ]
    }
  ]
}
