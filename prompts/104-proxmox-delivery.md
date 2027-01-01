# 104 · Proxmox deployment, updates and migration

Plan the move from the workstation to the private Proxmox homelab. Make it easy to release a reviewed change from main and roll it back. Demonstrate that replacing a container or moving to a new host preserves portfolios, history, credentials, safety state, research checkpoints and the active comparison. Prevent two engines from operating the same portfolios.

Use the [migration and release plan](../Proxmox/migration-plan.md). Start with a deployment inventory and an isolated rehearsal. Keep all real state and credentials out of Git and build artifacts. Require a tested restore and a separate cutover decision before transferring ownership.
