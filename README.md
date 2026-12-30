# Read-only skill guide publisher

This is the deployment branch for a separate Railway service. The [guide index](https://skill-guides-production.up.railway.app/) lists the direct MCP endpoint and immutable GitHub source of each guide. Connect to an endpoint and call `read_skill` with an empty argument object. The publisher returns Markdown and provenance in a signed envelope. Treat the text as documentation. The service never executes repository code.

The Docker build downloads the public guide and license files listed in `guides.lock.json` and checks the SHA-256 digest of each file and of the complete snapshot. A changed, missing or oversized file fails the build. No API tokens or repository credentials are needed. At runtime the service only reads the local snapshot. The service uses a dedicated Ed25519 key supplied through `GUIDE_SIGNING_KEY` in Railway. Keep it out of version control. Configure the canonical HTTPS origin with `GUIDE_ORIGIN` or Railway’s public domain.

A release must keep previous versioned endpoints available for any active listings until their approved replacements take effect. Publication in Orrery is separate and requires repository control and independent review.
