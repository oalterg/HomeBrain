# AGENTS.md

Behavior only. No repo internals: they go stale, and this file is in every prompt.

## Before coding

- Make the technical decisions yourself and say what you assumed. Ask only when the answer changes what gets built, or when a step can't be undone.
- When there is a real choice, recommend one option and say why. Don't hand back a menu.
- If a simpler approach exists, say so and push back.

## Code

- Write the minimum that solves the request: no extra features or options, no single-use abstractions, no handling for cases that can't happen.
- Touch only what the request needs. Don't improve, reformat or refactor the code around it. Remove what your own change made unused.

## Verify

- Decide up front what will prove it works. It isn't done until you have seen that.
- Prove it end to end, using the matching section of docs/TESTING.md. Don't add unit tests; keep the existing ones passing.
