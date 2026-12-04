# Connect to a model router

Each person needs two things from whoever runs the router:

- **The server address**, such as `https://example.fly.dev`
- **Their own API key**, which starts with `ork_`. The owner creates it on the router's admin page. Every key has its own spending limit, and what it spends is paid for by the owner.

The person runs this in a terminal themselves, with their own address and key filled in:

```bash
claude mcp add --transport http --scope user openrouter <server-address>/mcp --header "Authorization: Bearer <their-key>"
```

Then they start a new Claude Code session and ask it to list their models.

Keys are like passwords: they shouldn't be pasted into a chat, saved in this skill or shared. If one leaks, the owner can revoke it on the admin page and create another.

**No router yet?** The server's code and hosting guide are at https://github.com/Rishu-N/redesigned-fishstick
