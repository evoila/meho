## Note
The approval card of a multi-step operation lists every write step of the run, and every read that its own declaration can make wait, as a step that may ask for its own approval (`card_steps_ask_again`), each with a short reason when a known rule gives one. With one such step or more, the card also carries one sentence (`card_ask_again_note`): after a step asked for its own approval, each later write step that needs a person asks for a new approval as well. The REST and MCP approval reads and the web console show both. A card stored by an older release has neither key and shows nothing.

## Action
Nothing to do.
