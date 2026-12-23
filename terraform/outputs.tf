output "tunnel_token" {
  description = "Cloudflare Tunnel token — set as CLOUDFLARE_TUNNEL_TOKEN in .env"
  value = base64encode(jsonencode({
    a = var.cloudflare_account_id
    t = cloudflare_zero_trust_tunnel_cloudflared.homelab.id
    s = random_id.tunnel_secret.b64_std
  }))
  sensitive = true
}

output "tunnel_id" {
  description = "Cloudflare Tunnel ID"
  value       = cloudflare_zero_trust_tunnel_cloudflared.homelab.id
}

output "srv2_tunnel_token" {
  description = "Cloudflare Tunnel token for srv2 — set as CLOUDFLARE_TUNNEL_TOKEN in srv2/.env"
  value = base64encode(jsonencode({
    a = var.cloudflare_account_id
    t = cloudflare_zero_trust_tunnel_cloudflared.srv2.id
    s = random_id.srv2_tunnel_secret.b64_std
  }))
  sensitive = true
}

output "srv2_tunnel_id" {
  description = "Cloudflare Tunnel ID for srv2"
  value       = cloudflare_zero_trust_tunnel_cloudflared.srv2.id
}
