<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/sourceant-lockup-colour-dark.svg">
    <img src="docs/assets/sourceant-lockup-colour.svg" alt="SourceAnt" width="240">
  </picture>
</p>

<p align="center"><strong>Software intelligence for you and your coding agents.</strong></p>

AI is writing code faster than you and your team can understand it. SourceAnt helps you stay ahead. It shows you what is being built, checks changes against your decisions and requirements, and keeps your system architecture visible as the code moves.

Let agents move fast without losing control of where the software goes. Runs on your computer, no account required.

## Install

**In a terminal**

~~~bash
curl -fsSL https://raw.githubusercontent.com/sourceant/cli/main/scripts/install.sh | sh
sourceant setup
~~~

Then run `sourceant review` in any checkout to read it.

**Through your coding agent**

Paste into Claude Code or Codex:

~~~text
Install SourceAnt (curl -fsSL https://raw.githubusercontent.com/sourceant/cli/main/scripts/install.sh | sh, then sourceant setup), connect its MCP server at http://127.0.0.1:8930/mcp, then call get_setup and follow it until it says done.
~~~

The agent can set it up to run on your Claude Code or Codex subscription, or send you to the browser to choose a model.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/requirements-flow-dark.webp">
    <img src="docs/assets/requirements-flow-light.webp" alt="A password reset spec playing as a film in the browser: a request from an address with no account reaches the checks the Auth Service makes and ends as Unknown" width="900">
  </picture>
</p>

## Use cases

Out of the box, on your own machine:

- **Local code review.** Read a checkout through the same reviewer a pull request goes through.
- **Review on pull requests.** The same reviewer on the forge, commenting where the line is.
- **Requirements you can play.** Describe what the software should do to your coding agent. It writes the spec, SourceAnt sends you a link, and you play each scenario before you approve it. Every review then checks the change against it.
- **Knowledge.** What you decided, kept between sessions and linked to the code that carries it.
- **Code graph.** Every repository you add, parsed into files, symbols and the relationships between them.
- **Skills over MCP.** Choose and apply your skills from coding tools that support MCP prompts.
- **One place for every index.** All your repositories in a single local store, each under its own scope, and nothing written into your folders.
- **Review across repositories.** A change in one repository read against the others it reaches.

## Requirements

Ask your agent for what you want, in plain words:

> Write a SourceAnt spec for password reset: the same answer whether or not the address has an account, three emails an hour at most, links that work once for 30 minutes, and every old session signed out after the change.

Your agent writes the spec, since it already knows your code and the conversation. SourceAnt records it, runs every scenario, and answers with a link. Open it and you get:

- **Flow.** Each scenario played step by step, as a map, a sequence or a state machine.
- **Requirements.** Every requirement with whether it is met, failing, or not yet tested, and the code that carries it.
- **Open.** The questions the draft could not answer and the findings of the readers, for you to settle with the assistant beside it.
- **Document.** The spec written out for people, ready to share.

You approve it in the browser. Your agent can draft and edit, but only you approve. From then on:

- Every review names the requirements the change touches, and says which it breaks and why.
- Tests that name a requirement mark it met or failing. With pytest, `record_property("requirement", "FR-ResetPassword.change")`, then:

~~~bash
sourceant verify --junit report.xml
~~~

## Commands


| | |
|---|---|
| `sourceant review` | Review the checkout you are in |
| `sourceant repo add <path>` | Add a repository and read it into the graph |
| `sourceant repos` | What is added, and when each was last read |
| `sourceant graph <repository>` | What the indexer found in one repository |
| `sourceant architecture` | Components and what they depend on |
| `sourceant ui` | Open reviews and requirements in a browser |
| `sourceant specs` | Every spec and how its requirements stand |
| `sourceant spec <id> --open` | One spec, opened in the browser |
| `sourceant verify --junit <report>` | Mark requirements met or failing from a test run |
| `sourceant mcp` | Connect an MCP client over standard input and output |
| `sourceant status` | Whether the agent and the indexer are running |
| `sourceant stop` | Stop the agent and its core |

A client that speaks HTTP goes to `http://127.0.0.1:8930/mcp` instead, and reads
the same graph a review reads.

Docs: [sourceant.ai/docs](https://sourceant.ai/docs).

## How it works

SourceAnt parses your repositories into one graph and serves it over MCP, so
your coding tools read what its reviews read. Knowledge you record sits in
that graph beside the code it governs, so a review of one file finds the
decision that constrains it.

| | |
|---|---|
| Code | `search_code`, `trace_code` |
| Local indexing | `get_index_status`, `index_repository` |
| Skills | `search_skills`, `get_skill`, `save_skill`, `delete_skill` |
| Knowledge | `put_knowledge`, `search_knowledge`, `put_knowledge_relationship` |
| Specs | `draft_spec`, `check_spec`, `edit_spec`, `show_flow`, `review_spec`, `compare_spec`, `get_spec` |
| Requirements | `put_requirement`, `link_requirement`, `search_requirements`, `get_requirement_coverage`, `record_test_results` |
| Setup | `get_setup`, `use_model_endpoint` |
| System | `put_topology_entity`, `put_topology_relationship`, `traverse_topology` |
| All of it, in one pack | `get_context` |

You ask for it in plain language:

> Remember that project shop uses signed webhook requests. Store it as an approved decision.

> Connect the signed webhook decision to the rule that rejects unsigned requests.

> Get the approved knowledge related to the signed webhook decision before changing its handler.

## Reviews across repositories

A change can break a repository it never mentions. Rename a route, and the client that calls it breaks under the old name. That name is nowhere in the diff.

SourceAnt records how your repositories are joined, and reviews across that join. A review searches each repository the change reaches for what would break there. A repository it could not read is named rather than skipped.

The joins come from two places. A manifest declares a dependency. A URL one service calls is declared nowhere, so a model reads the code for those and proposes them, quoting the lines. You approve a proposal before it counts.

## SourceAnt Cloud

The core is MIT licensed and self-hostable in full. [SourceAnt Cloud](https://app.sourceant.ai) runs the same engine with a managed layer on top: memory your team curates, contract analysis, continuous indexing at scale, the explorable graph, workspaces and roles, and analytics.

Your machine and the cloud speak the same specs. Create a token under MCP tokens in the dashboard, then:

~~~bash
sourceant login --token <token> --host <the MCP address shown with it>
sourceant spec push <id>                  # a spec drafted here, for your team to approve
sourceant specs --cloud                   # what the workspace has, and how each stands
sourceant verify --junit report.xml --cloud   # CI results for the whole team
~~~

The same token connects your coding agent to the workspace instead of your machine, so a spec it drafts lands where your team reviews pull requests.

---

| License | Contact | Maintainer | Contributing |
|---|---|---|---|
| [MIT](LICENSE.md), copyright Whilesmart LLC | hello@sourceant.ai | [WhileSmart](https://whilesmart.com) | [CONTRIBUTING](CONTRIBUTING.md) |

<a href="https://github.com/sourceant/sourceant/graphs/contributors">
  <img src="https://contrib.rocks/image?repo=sourceant/sourceant" />
</a>
