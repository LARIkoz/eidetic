# Documents

## For users

| Document | Read it when |
| --- | --- |
| [README](../README.md) · [на русском](../README.ru.md) | you want to know what Eidetic is and install it |
| [Settings](settings.md) | you want semantic search, capture, export, another agent, or to remove Eidetic |
| [How it works](how-it-works.md) | you wonder why a note ranks high or low, or what Claude sees at session start |
| [The note format](MEMORY-SCHEMA.md) | you write notes by hand |
| [Topic bases](topic-bases.md) | you want to attach API documentation or a book to a project |
| [Prompts to copy](prompts.md) | you want your agent to do the installation or build a base |
| [Resource budget](resource-budget.md) | you want to change how much of the computer Eidetic may use |

## For agents

- [AGENTS.md](../AGENTS.md): installing Eidetic for a user
- [llms.txt](../llms.txt): what Eidetic is, in short

## For developers

- [CONTRIBUTING.md](../CONTRIBUTING.md) and [CLAUDE.md](../CLAUDE.md): rules for changes
- [CONTEXT.md](../CONTEXT.md): vocabulary of the code
- [Engine API](engine.md): use the embedding and vector search from Python
- [Engine worker protocol](core-sdk-contract-v1.md): the same over JSON lines, for other programs
- [Bounded recall](bounded-recall.md): deadlines and what happens when a model is slow
- [Semantic maintenance](semantic-maintenance.md): retries in the experimental layers

## Design decisions

- [0001 Cards from transcripts](adr/0001-transcript-grounded-acquisition.md) (experimental layer M3)
- [0003 Core and SDK](adr/0003-core-sdk-boundary.md)
- [0004 Durable ingestion](adr/0004-core-owned-durable-ingestion.md) (accepted, not implemented)

There is no public decision with the number 0002.

Old working notes, kept for the record: [archive](archive/README.md).
