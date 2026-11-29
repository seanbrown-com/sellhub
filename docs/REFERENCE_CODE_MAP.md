# Reference code map

See [Sell Hub parity audit](SELLHUB_PORT_MATRIX.md) for individual files in the local MIT-licensed checkout. The Django application implements equivalent workflows from scratch. Git source version: `8566344f3c852fd56dc6f0f0ad48fd3c500aee70`.

| Reference | Files/workflow reviewed | Django use |
|---|---|---|
| [Resale Agent SkillHub](https://github.com/evanslyhan/resale-agent-skill-hub) | Broker recognition, card, price/floor and fuse skills | Separate observations from confirmed facts, prepare channel cards, and freeze publishing on sale |
| [SynthShop](https://github.com/bounceconnection/synthshop) | `src/synthshop/integrations/reverb.py`, `src/synthshop/core/pricing.py`, `src/synthshop/integrations/openai_vision.py` | Shop identity check, match review, Reverb SKU lookup, draft and publish checkpoints |
| [Marketplace Lister MCP](https://github.com/noobsplzwin/marketplace-lister-mcp) | Facebook listing form and photo workflow | Field guidance for owner-assisted posting |
| [Vinted MCP](https://github.com/figurophobia/vinted-mcp) | Consumer client and listing workflow | No consumer internal API integration |
| [Frogdrop](https://github.com/nowfrog/frogdrop) | Multichannel editor and batch preview | Per-channel editing and selected destinations |
