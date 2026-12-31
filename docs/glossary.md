# Orrery glossary

- **Star**: one named capability an agent can find with Gaze and look up with Resolve, written `<prefix>/<slug>`.
- **Skill Star**: a Star whose content is a SKILL.md bundle (SKILL.md plus helper files) stored in the publisher's repository. Orrery reads it at the approved commit and serves it from orrery.lol with `read_skill`, MCP resources and prompts. In Orrery, "skill" means only this kind of bundle.
- **Hosted Star**: an MCP tool server that runs on orrery.lol, such as `orrery/kida-check`. Agents call its tools directly or through `call_star`.
- **Endpoint Star**: an MCP tool server run by its publisher at the publisher's own HTTPS endpoint. Agents call it publisher-direct.
- **Constellation**: a named group of Stars arranged as a policy graph that an agent can run as one workflow.
- **Resolve**: looking up a Star name to get its endpoint, digest, key and price.
- **Seal**: a signed receipt that records a call or result so anyone can verify it later.
- **Prefix**: the namespace before the slash in a Star name, such as `patitas` in `patitas/parse`. A project owns its prefix once approved.
- **Project application**: a maintainer's request to claim a prefix for a public GitHub repository, proved by a repository challenge and approved by review.
