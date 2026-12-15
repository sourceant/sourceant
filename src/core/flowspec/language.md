# Flowspec 0.2 Language Specification

Status: Draft · Version: 0.2 · IR: 1

## 1. Overview

Flowspec is a plain-text language for software specifications. A spec file is the single source of truth. The compiler checks it, runs it, and projects it into an animated workflow, a requirements document, acceptance tests and a verification report. Nobody edits those outputs by hand.

A spec describes six parts. Flows are one of them, not the whole language:

| Part | Keywords | Answers |
| --- | --- | --- |
| Structure | `system`, `actor`, `entity`, field types, derived fields, `moves` | Who takes part and what data exists |
| Behaviour | `flow`, steps, `if`, `on`, `goto`, `end` | What happens, in what order, between which actors |
| Constraints | `rule`, `policy`, `invariant`, `quality` | What must always or never be true, and who may act |
| Contracts | `endpoint` | How the outside world starts a flow and what it gets back |
| Examples | `fixture`, `scenario` | Concrete runs with data and expected results |
| Evidence and gaps | `verify`, `question` | Whether each requirement is met, and what is still unknown |

### Design goals

1. **Readable by product people.** Steps read as sentences: `charge: Orders -> Payments : charge the card`.
2. **Precise enough to run.** Rules are Boolean expressions, steps change typed state, external answers pick branches.
3. **Animation is a projection.** Each scenario produces a deterministic trace. Every view (map, sequence, state) replays the trace.
4. **Requirements, tests and evidence stay in sync.** Each requirement has a stable ID derived from a step name, so evidence survives edits.
5. **Never invent missing behaviour.** Unknowns are declared with `question` and appear as gaps in the document. Unhandled answers are reported, not guessed.
6. **Safe by construction.** Expressions use a small interpreter with no access to host code. Invariants, policies and state machines are checked after every step.

### Pipeline

1. Parse lines and indentation into a syntax tree.
2. Resolve names: actors, entities, fields, rules, steps, outcomes.
3. Type-check effects and enum values, and run the static checks in section 10.
4. Compile each flow into a small instruction list.
5. Run every scenario and record its trace.
6. Project: workflow views, requirements document, verification status, Markdown export.

## 2. Lexical structure

A spec is a UTF-8 text file, conventionally named `*.flow`, read one line at a time.

- **Statements.** One statement per line. Blank lines are ignored.
- **Comments.** `#` at the start of a line, or after a space outside quotes, starts a comment to the end of the line.
- **Indentation.** Lines indented under `entity`, `flow`, `if`, `on`, `fixture` or `scenario` belong to it. Any amount of indentation works; a tab counts as two spaces. Lines in one block must share the same indentation.
- **Identifiers.** Letters, digits and `_`, starting with a letter or `_`. Case-sensitive. No spaces.
- **Paths.** `Entity.field`, for example `Order.status`. Only one level of nesting.
- **Strings.** Double-quoted prose with no escape sequences. Strings describe; they never change meaning.
- **Numbers.** Decimal, for example `15000` or `0.5`. There is no separate currency type at run time: `money` is a number.
- **Durations.** A number plus `ms`, `s`, `m` or `h`, for example `3s` or `500ms`.
- **Reserved words in expressions.** `and`, `or`, `not`, `true`, `false`.

Keywords such as `rule` or `flow` are recognised by position at the start of a line, so they can still be used as words inside strings.

## 3. Structure declarations

Structure says who takes part and what data exists. Every name used later must be declared here.

### system, version, purpose

```
system "ShopLite Checkout"
version 0.2
purpose "Let a customer pay for the items in their cart and receive an order confirmation."
```

Metadata for the document title and introduction. Each may appear once.

### actor

```
actor Payments external "Payment Gateway" "Third party that charges cards"
```

`actor Id type "Display name" "Role"`. The role string is optional.

| Type | Meaning | Effect on outputs |
| --- | --- | --- |
| `person` | A human | Steps from a person read "the X shall let the person ...". Drives the mock screen. |
| `ui` | A screen or app the person uses | Shown as a screen in the mock UI card |
| `service` | Software you own | Plain functional requirement |
| `external` | Software someone else owns | Drawn with a globe icon; usually the target of `await` |

### entity and fields

```
entity Stock "Stock for the items in the cart"
  on_hand  : number = 10
  reserved : number = 0
  free     : number := Stock.on_hand - Stock.reserved
```

An entity is a named record. In v0.2 each entity has exactly one instance during a run, so `Stock.free` always means the same record. Fields are indented under the entity.

| Form | Meaning |
| --- | --- |
| `name : type` | Stored field with the type's default start value |
| `name : type = literal` | Stored field with an explicit start value |
| `name : A \| B \| C = A` | Enum. The first value is the default start value. |
| `name : type := expr` | Derived field. Recomputed after every change. Steps cannot assign it. |
| `name moves A -> B \| C` | State machine rule for an enum field (below) |

Types are `number`, `money`, `text`, `bool`, `uuid`, `date` and enums. Defaults are `0` for numbers, `false` for `bool`, the first value for enums and an empty string otherwise. `uuid` and `date` are text in v0.2.

### State machines

```
status : NONE | PENDING | PAID | FAILED | CANCELLED = NONE
status moves NONE -> PENDING
status moves PENDING -> PAID | FAILED | CANCELLED
```

Once an enum field has at least one `moves` line, it becomes a state machine. A step may only change it along a declared move. Setting it to its current value is allowed. Any other change stops the run with a state machine violation. Values with no outgoing move are final states. The playground draws every state machine in its States view.

## 4. Constraint declarations

Constraints are things that must hold regardless of which path a flow takes. They differ in when the compiler checks them.

| Declaration | Syntax | Checked | When it fails |
| --- | --- | --- | --- |
| Rule | `rule Id "text" [when expr]` | When an `if` uses it, and before every step that lists it in a `rule` note | Used in `if`: picks the branch. Listed on a step: the run stops. |
| Policy | `policy Id "text" for Actor when expr` | Before every step performed by that actor | The run stops with a policy violation |
| Invariant | `invariant Id "text" when expr` | At the start of a run and after every step | The run stops with an invariant violation |
| Quality | `quality Id category "text"` | Not checked by the compiler | Needs real evidence through `verify` |
| Question | `question Id "text"` | Never | Listed as an open gap |

### rule

```
rule stock_ok   "Every item in the cart must be in stock."  when Stock.free >= Cart.qty
rule token_only "Card numbers are never stored, only the gateway token."
```

A rule with `when` is executable. It can appear by name inside any expression, where it evaluates to `true` or `false`. A rule without `when` is documentation only: steps can still reference it to record which step enforces it, but it cannot be evaluated.

### policy

```
policy signed_in_only "Only a signed-in customer can check out." for Customer when Session.signed_in
```

Policies express permissions: who may act, and under what condition. The check runs before the step's effects, so a blocked step changes nothing.

### invariant

```
invariant no_oversell "Reserved stock never exceeds stock on hand." when Stock.reserved <= Stock.on_hand
```

Invariants are system-wide guarantees. The starting data of every scenario must satisfy them too.

### quality

```
quality Q1 performance "95% of checkouts complete within 5 seconds."
```

The category is free text, for example performance, security, availability or accessibility. Step timings written with `within` also become derived performance requirements.

### question

```
question OQ1 "Do we keep the cart when an order is cancelled?"
```

At the top level a question is about the whole system. Inside a flow it attaches to the step written just before it. Questions keep unknowns visible instead of letting an author, or an AI assistant, fill them in silently.

## 5. Flows

A flow is a named workflow: an ordered list of steps between actors, with branches, jumps and named outcomes. Everything indented under `flow` belongs to it.

```
flow PlaceOrder "Place an order"
  trigger "the Customer clicks Pay on the cart page"
  pre "the cart page is open"
  ...
  end Paid "The order is paid, stock is reserved and the customer has a confirmation"
```

| Header line | Meaning |
| --- | --- |
| `trigger "text"` | What starts the flow. Becomes the When of every scenario. |
| `pre "text"` | A precondition in prose. May repeat. Becomes part of Given. |
| `post "text"` | A postcondition in prose. Optional. |

Header lines are allowed only at the top level of the flow, not inside branches.

### Steps

```
charge: Orders -> Payments : charge the order total to the card | Order.attempts += 1 | await approved, declined, timeout | within 3s | rule can_retry
```

`name: From -> To : action | note | note ...`

- **Name.** Unique inside the flow. It becomes the stable requirement ID `FR-<Flow>.<name>`, so inserting or moving steps never renumbers other requirements.
- **From and To.** Declared actors. From performs the action; To receives it. They may be the same actor.
- **Action.** A verb phrase in plain words. It is written into the requirement sentence as is.

| Note | Meaning |
| --- | --- |
| `Entity.field = expr` | Set a field |
| `Entity.field += expr`, `-= expr` | Increase or decrease a number field |
| `rule r1, r2` | The step enforces these rules. Executable rules must hold before the step runs. |
| `await a, b, c` | The step waits for an answer from its target. The first answer is the default. |
| `within 3s` | Time limit. Also becomes a derived performance requirement. |

### Branches

Branches are indented under a header line.

```
if not stock_ok "An item is out of stock"
  cancel:     Orders -> WebApp   : cancel the order | Order.status = CANCELLED
  show_stock: WebApp -> Customer : show which items are out of stock
  end OutOfStock "No order is placed and no money is taken"
```

- `if expr ["label"]` runs its lines when the expression is true. The label names the condition in requirements and in the animation; without one, the expression itself is used.
- `on answer ["label"]` runs its lines when the awaited step just before it got that answer. Several `on` blocks may follow one step. The first awaited answer is the default and needs no `on` block. Any other answer with no `on` block continues the main path, and the compiler warns about it.
- Branches can nest to any depth. Steps inside a branch produce requirements that start with "If ...", listing every enclosing condition.

### Ending a path

| Line | Meaning |
| --- | --- |
| `end Id "text"` | Finish the run with a named outcome. Outcome IDs are unique per flow. |
| `goto step` | Jump to a named step anywhere in the same flow. This is how retries and loops are written. |
| `continue` | Leave the branch and carry on after it. This is also what happens when a branch has no ending line. |

The main path should finish with `end`. Scenarios and endpoints refer to outcomes by ID.

```
on declined "The card is declined"
  decline: Orders -> WebApp : report the decline reason
  if can_retry "The customer has payment attempts left"
    retry: WebApp -> Customer : ask for another payment method
    goto charge
  release: Orders -> Inventory : release the reserved stock | Stock.reserved -= Cart.qty
  fail:    Orders -> WebApp    : mark the order as failed | Order.status = FAILED
  end PaymentFailed "The order is failed and the stock is released"
```

## 6. Expression language

Expressions appear in `when` clauses, `if` lines, effects, derived fields, fixtures, `given` and `expect`. A small interpreter evaluates them. They cannot call functions, reach the network or run host code.

| Element | Examples | Value |
| --- | --- | --- |
| Number | `0`, `15000`, `0.5` | Number |
| String | `"EUR"` | Text |
| Boolean | `true`, `false` | Boolean |
| Field path | `Order.status`, `Stock.free` | The field's current value |
| Enum value | `PAID`, `CANCELLED` | Text equal to the value's name |
| Rule name | `stock_ok` | The rule's condition, evaluated now |

Operators, from lowest to highest precedence:

1. `or`
2. `and`
3. `not` (prefix)
4. Comparison: `==`, `!=`, `<`, `<=`, `>`, `>=` (one per expression level, not chained)
5. `+`, `-`
6. `*`, `/`
7. Unary `-`
8. Parentheses

### Rules for names

- A bare name is first looked up as a rule, then as an enum value. Anything else is a compile error.
- A rule used in an expression must have a `when` condition.
- A rule may refer to other rules. A rule that refers to itself, directly or through others, fails when evaluated.

### Values and types

- `and` and `or` short-circuit and return a Boolean.
- `==` and `!=` compare value and type exactly: `2 == "2"` is false.
- Division by zero gives "not a number", which makes every comparison false.
- The compiler checks that enum fields only receive their own values, and that number fields do not receive text or enum values. Full static typing of every expression is roadmap work.

## 7. Execution semantics

Every scenario is a deterministic run of one flow. The same spec and scenario always produce the same trace, so animations and test results are replayable.

### Starting state

1. Every stored field takes its start value: the declared literal, or the type default.
2. The scenario's fixture, if any, is applied line by line.
3. The scenario's `given` lines are applied in order. They override fixture values.
4. Derived fields are computed.
5. Every invariant is checked. If one fails, the run stops before the first step.

### Instructions

The compiler flattens each flow into a list of instructions. A program counter starts at the first one.

| Instruction | What happens |
| --- | --- |
| Step | Described below, then the next instruction |
| `if` | The expression is evaluated. True: enter the branch. False: skip past it. Both outcomes are recorded in the trace as a decision. |
| `on` | Compares the most recent answer of its step. Match: enter the branch and record it. No match: skip past it silently. |
| `goto` | Recorded, then the program counter moves to the named step |
| `end` | Recorded as the outcome. The run finishes. |
| End of a branch | Execution continues with the instruction after the branch |

### One step, in order

1. **Guards.** Every executable rule in the step's `rule` note is evaluated, then every policy for the step's From actor. If any is false, the step is recorded as blocked, nothing changes, and the run stops.
2. **Effects.** Effects apply left to right. Each one sees the changes made by the effects before it in the same step.
3. **State machines.** Each change to a state machine field must be a declared move, unless the value did not change.
4. **Derived fields** are recomputed.
5. **Answer.** If the step has `await`, it takes the next answer queued for it by the scenario. When the queue is empty, it takes the first declared answer.
6. **Invariants** are checked. A broken invariant or state machine stops the run.
7. **Trace.** The step is recorded with the state before and after, the changed fields, rule results and the answer.

### Limits and failure

- A run that executes 300 instructions without reaching `end` stops. This catches `goto` loops whose exit condition never becomes true.
- A run that falls off the end of the flow without an `end` line fails.
- A run that stops for any reason fails its scenario, unless the scenario expects that block with `expect blocked by`.
- Time is not simulated. `within` is a requirement, and the `timeout` answer is chosen by the scenario, not by a clock.

## 8. Interfaces

An endpoint is a contract between the outside world and a flow: which call starts it, and which status code each outcome returns.

```
endpoint POST /checkout starts PlaceOrder | Paid 201 | EmptyCart 422 | OutOfStock 409 | PaymentFailed 402 | GatewayDown 503
```

`endpoint METHOD /path starts Flow | Outcome code | ...`

- `METHOD` is one of GET, POST, PUT, PATCH, DELETE.
- The path is free text with no spaces.
- Each `Outcome code` pair maps an outcome of the flow to a three-digit HTTP status.

The compiler rejects an unknown flow or outcome, and warns about any outcome of the flow that has no status code. This catches the common gap where a new failure path is added to a flow but the API contract is never updated.

Request and response bodies, authentication and versioning are not part of v0.2. See the roadmap.

## 9. Scenarios, fixtures and verification

Scenarios are executable examples. Verification records real-world evidence. Together they decide whether each requirement is met.

### fixture

```
fixture LowStock
  Stock.on_hand = 1
```

A named, reusable set of starting values. Each indented line is `Entity.field = expr`.

### scenario

```
scenario RetryThenPay "First card is declined, the second works"
  answer charge = declined, approved
  expect Paid
  expect Order.attempts == 2
```

| Line | Meaning |
| --- | --- |
| `for Flow` | The flow to run. Optional when the spec has only one flow. |
| `using Fixture` | Apply a fixture first |
| `given Entity.field = expr` | Set a starting value. May repeat. |
| `answer step = a, b, c` | Answers that step returns, in order, one per time it runs |
| `expect Outcome` | The run must finish with this outcome |
| `expect expr` | This expression must be true in the final state |
| `expect blocked by Id[, Id]` | The run must stop because these rules or policies fail. Use it to show a policy works. It cannot be combined with other `expect` lines. |

A scenario passes when its run finishes without stopping and every expectation holds, or, with `expect blocked by`, when the run stops because the named rules or policies fail. Each scenario also becomes a Given/When/Then acceptance test in the requirements document, and an animation in the playground.

### verify

```
verify ThreeDeclines test "e2e/checkout.spec: declined three times" failed
verify FR-PlaceOrder.send monitor "Mail delivery dashboard, p95 under 60s" pending
```

`verify Target method "evidence" result`

- Target is a requirement ID, scenario, invariant, policy or quality ID.
- Method is `test`, `review`, `demo`, `monitor` or `inspection`.
- Result is `passed`, `failed` or `pending`.
- In practice CI writes these lines, or a separate evidence file, from real test results. Authors should not type `passed` by hand.

### Requirement status

Each functional requirement gets exactly one status, chosen by the first row that applies:

| Order | Condition | Status |
| --- | --- | --- |
| 1 | Evidence targets the requirement directly and any of it failed or is pending, or a test passed | Not met if any failed, else Pending if any pending, else Met |
| 2 | A scenario that exercises it has a passed test | Met |
| 3 | A scenario that exercises it has failed evidence | Not met |
| 4 | A scenario that exercises it has pending evidence | Pending |
| 5 | A scenario reaches it and passes in simulation | Simulated |
| 6 | No scenario reaches it | Uncovered |

Only a passed test makes a requirement Met. Passed review, demo, monitor or inspection evidence leaves the status to the rows below it.

Simulated is a separate level on purpose. It proves the specification is consistent, not that the software behaves that way.

The rows are applied in order, so a requirement exercised by one scenario with a passed test and another with failed evidence is Met. Failed evidence counts against a requirement only through row 1 (evidence that targets it directly) or when no exercising scenario has a passed test.

A derived performance requirement (`FR-<Flow>.<step>-T`) takes its status from row 1 only. Time is not simulated, so without evidence that targets it directly it is Uncovered. The status summary counts functional requirements only.

## 10. Static checks

The compiler runs these checks before any scenario. Errors block compilation and every output. Warnings still produce outputs and also appear in the editor.

| Area | Errors | Warnings |
| --- | --- | --- |
| Syntax | Unreadable line, bad indentation, unknown type, bad duration, empty branch, header line inside a branch | Line after `end` or `goto` that can never run |
| Names | Unknown actor, rule, field, flow, fixture, outcome, step or verify target; duplicate actor, rule, step name or outcome | Actor in no flow; rule used by no step or branch |
| Types | Enum value not allowed for its field; text or enum value assigned to a number; `+=` or `-=` on a non-number; assignment to a derived field; rule without `when` used in an expression |  |
| State machines | `moves` on a non-enum field; unknown value in a move |  |
| Branches | `on` not following an awaited step; `on` with an answer the step cannot give; `goto` to an unknown step | Awaited answer with no `on` branch; flow with no final `end` |
| Scenarios | `answer` for a step with no `await`, or an answer it cannot give; `expect` of an unknown outcome; missing `for` when there are several flows | Flow with no scenario |
| Contracts | Endpoint starts an unknown flow or maps an unknown outcome | Outcome with no status code |

After the checks pass, every scenario runs. A failing scenario is reported like an error, with the reason: which expectation failed and what the run actually produced, or which rule, policy, invariant or state machine stopped it.

### Diagnostic codes

Every diagnostic has a stable code, a severity and the line it applies to. Tools match on the code, never on the message.

| Code | Severity | Raised when |
| --- | --- | --- |
| `syntax` | error | A line cannot be read |
| `indentation` | error | Lines in a block do not line up, or a line is indented under one that takes no block |
| `unknown-type` | error | A field or actor type is not known |
| `bad-duration` | error | A `within` value is not a duration |
| `empty-branch` | error | `if` or `on` has no lines |
| `header-in-branch` | error | `trigger`, `pre` or `post` inside a branch |
| `unreachable` | warning | A line after `end` or `goto` in the same block |
| `unknown-actor`, `unknown-rule`, `unknown-field`, `unknown-flow`, `unknown-fixture`, `unknown-outcome`, `unknown-step`, `unknown-target` | error | A name is used but not declared |
| `unknown-name` | error | A bare name in an expression is neither a rule nor an enum value |
| `duplicate-actor`, `duplicate-entity`, `duplicate-field`, `duplicate-rule`, `duplicate-policy`, `duplicate-invariant`, `duplicate-quality`, `duplicate-question`, `duplicate-flow`, `duplicate-step`, `duplicate-outcome`, `duplicate-fixture`, `duplicate-scenario` | error | An ID is declared twice |
| `unused-actor` | warning | An actor takes part in no flow |
| `unused-rule` | warning | A rule is used by no step, branch or other expression |
| `enum-value` | error | An enum field receives a value that is not one of its own |
| `number-assign` | error | A number field receives text or an enum value |
| `not-a-number` | error | `+=` or `-=` on a field that is not a number |
| `derived-assign` | error | A derived field is assigned |
| `rule-without-when` | error | A rule with no `when` is used in an expression |
| `moves-not-enum` | error | `moves` on a field that is not an enum |
| `unknown-move-value` | error | A move names a value the field does not have |
| `on-without-await` | error | `on` does not follow an awaited step |
| `unknown-answer` | error | `on` or `answer` names an answer the step cannot give |
| `unhandled-answer` | warning | An awaited answer other than the first has no `on` branch |
| `no-final-end` | warning | The main path of a flow does not finish with `end` |
| `answer-without-await` | error | A scenario answers a step that does not await |
| `missing-flow` | error | A scenario has no `for` and the spec has several flows |
| `flow-without-scenario` | warning | No scenario runs a flow |
| `outcome-without-code` | warning | An outcome of an endpoint's flow has no status code |
| `scenario-failed` | error | A scenario's run stopped or an expectation did not hold |
| `too-large` | error | The spec is over 200 KB |

Not checked in v0.2: unreachable steps behind conditions that can never be true, expressions whose types do not match, and whether a `goto` loop always terminates. The 300-instruction limit catches the last one only at run time.

## 11. Generated outputs and identifiers

All outputs are projections of the compiled model and the scenario traces. None of them carries information the spec does not.

### Workflow views

| View | Shows | Driven by |
| --- | --- | --- |
| Map | Actors on a ring; a labelled packet travels between them; visited paths light up | Step events |
| Sequence | Classic lifelines with one row per trace event, including decisions, jumps and outcomes | All trace events |
| States | Every state machine, with the current state and the transition just taken highlighted | State before and after each step |
| Side panels | The requirement for the current step, rule results with the values used, the answer, field changes, open questions, a mock screen of what the person sees, and the full data state | The current trace event |

### Requirement sentences

Each functional requirement is one sentence built from its step:

| From actor | Sentence |
| --- | --- |
| `person` | The *To* shall let the *From* *action*. |
| any other | The *From* shall *action*. |

Actors appear by display name. A step inside branches starts with "If", followed by each enclosing condition joined with "and": the branch label, or the expression when there is no label, or "*step* answers *answer*" for an unlabelled `on`. The derived performance requirement adds "within *duration*".

`submit: Customer -> WebApp : submit the cart` becomes "The Web App shall let the Customer submit the cart." Under `on declined "The card is declined"`, `decline: Orders -> WebApp : report the decline reason` becomes "If the card is declined, the Order Service shall report the decline reason."

### Requirements document

1. Purpose and scope, with counts and the status summary
2. Actors
3. Data model, including state machine tables
4. Interfaces
5. Functional requirements per flow, one per step, with status
6. Business rules and policies, with where each is used
7. Invariants
8. Quality requirements, stated and derived from `within`
9. Acceptance scenarios in Given/When/Then form, with the simulation result and the requirements each exercises
10. Verification and traceability
11. Open questions

The document exports to Markdown.

### Intermediate representation

The compiler's output is a versioned JSON document, the IR, described in `ir.md` and `ir-v1.schema.json`. Every view, the requirements document and every tool reads the IR, never the source text. A change that removes or renames an IR field raises the IR version.

### Identifiers

| Item | ID | Stable when |
| --- | --- | --- |
| Functional requirement | `FR-<Flow>.<step>`, for example `FR-PlaceOrder.charge` | The flow and step keep their names |
| Derived performance requirement | `FR-<Flow>.<step>-T` | Same |
| Rule, policy, invariant, quality, question, scenario, outcome | As written by the author | The author keeps the name |

Renaming a step is a deliberate act: it changes the requirement ID, and any `verify` line pointing at the old ID becomes a compile error until it is updated.

## 12. Look

A look says how the spec is staged when it plays: where each actor sits, its icon, what travels on each step, what a screen shows, and what is said. It is written once, in a `look` block, usually by the same author or agent that wrote the behaviour.

A look never changes behaviour. Requirements, their IDs, scenarios and statuses come only from the rest of the spec. The compiled spec carries a `behaviour` revision that leaves the look out, so restyling an approved spec keeps it approved. Every problem in a look is a warning on its line; that line is left out and everything else still plays.

```
look
  brand "Acme"
  place Phone   device "Their phone"
  place Backend room   "Our backend"   icon solar:server-2-bold-duotone
  place Outside cloud  "Outside"

  actor User    in Phone   icon solar:user-bold-duotone
  actor WebApp  in Phone   icon solar:smartphone-bold-duotone  screen phone
  actor Auth    in Backend icon solar:shield-keyhole-bold-duotone
  actor Mailer  in Outside icon logos:sendgrid-icon

  thing Address "{Account.email}" icon solar:letter-opened-bold-duotone
  thing Link    "Reset link"      icon solar:key-bold-duotone  shows Token.status

  carry RequestReset.submit Address
  carry RequestReset.send   Link label "Reset your password" leaves

  show Token.status      "Reset link"      icon solar:key-bold-duotone
  show Account.sessions  "Signed in"       icon lucide:laptop  as items
  show Requests.sent     "Links this hour" as pips of 3
  show Account.exists    "Account"         as flag
  word Account.exists true  "exists"
  word Account.exists false "none"

  tone RequestReset.Sent     good
  tone RequestReset.Bounced  bad
  tone RequestReset.send.bounced bad

  screen RequestReset.start "Sign in"  field "Email"  link "Forgot password?"
  screen RequestReset.ask   "Forgot password"  field "Email" "ana@example.com"  button "Send link"
  screen RequestReset.confirm "Check your email"  text "If that address has an account, a link is on its way."
  screen RequestReset.pretend like RequestReset.confirm

  say RequestReset.pretend "Word for word what a real account gets."

  twin LinkSent UnknownEmail "One reply, whatever happened"
```

### Naming steps and icons

- A step is `Flow.step`. A bare step name works when only one flow has it.
- An outcome is `Flow.Outcome`. An answer is `Flow.step.answer`.
- An icon is `library:name` from the libraries SourceAnt ships: `solar` (duotone and line styles, names end in `-bold-duotone` or `-linear`), `lucide`, `tabler`, and `logos` (company and product logos in colour, such as `logos:stripe`, `logos:postgresql`, `logos:github-icon`). Use the `find_icons` tool to search. Icon names describe the picture, not the business, so search for what it looks like: `utensils` or `chef hat` for a restaurant, `shield` for insurance. An unknown name is a warning that suggests close ones.
- Text in quotes may include `{Entity.field}`, replaced by that field's value at that moment of the run.

### Lines

| Line | Meaning |
| --- | --- |
| `brand "Name" [icon i]` | The product name shown on screens |
| `place Id frame "Name" [icon i]` | An area of the stage. Frames: `device` (people and their screens), `browser`, `terminal`, `room` (your systems), `cloud` (other companies), `plain`. Places appear left to right in the order written. |
| `actor Actor in Place [icon i] [screen phone\|tablet\|browser\|terminal] [caption "text"]` | Where an actor sits. An actor with `screen` is drawn as that device and shows the screens below. |
| `thing Id "Label" icon i [shows Entity.field]` | Something that travels. `shows` adds the field's current value to its label, so a token can read ISSUED, then USED. |
| `carry Flow.step Thing [label "text"] [leaves]` | What travels on that step. `leaves` keeps a card of it at the receiver, such as an email at the mail provider. |
| `show Entity.field "Label" [icon i] [as value\|count\|pips\|items\|flag] [of N] [unit "u"]` | A field shown in the state panel. `pips of N` draws N slots, `items` draws one icon per unit, `flag` reads a bool. |
| `word Entity.field VALUE "text"` | How one value reads, after the field's `show` line |
| `tone Flow.Outcome good\|warn\|bad\|neutral` | How an ending is coloured. Without a tone, the main path's ending is good and the rest are neutral. |
| `tone Flow.step.answer good\|warn\|bad\|neutral` | How an awaited answer is coloured |
| `screen Flow.step "Title" part …` | What the screen shows once that step happens. Only steps to or from an actor with a screen. `Flow.start` is the screen before the first step, shown on the first actor with a screen that the flow's steps reach. Other screen actors start blank until a step reaches them. |
| `screen Flow.step like Flow.other` | The same screen as one declared above |
| `say Flow.step "text"` | One line of narration while the step plays |
| `twin Scenario Scenario … "caption"` | Scenarios that must end on the same screen. The compiler takes the last screen each run passes (the `screen` of the last step it takes that has one), fills it with that run's state, and warns when they differ or when no step of theirs has a screen. `put_spec` answers whether each twin matched. |

### Screen parts

| Part | Shows |
| --- | --- |
| `title "text"` | A heading inside the screen |
| `text "text"` | A paragraph |
| `note "text"` | A success notice |
| `error "text"` | An error message |
| `field "Label" ["value"]` or `field "Label" from Entity.field` | An input. A value is typed out when the step comes from a person. |
| `secret "Label" from Entity.field` | A password field with as many dots as the number in the field |
| `button "text"`, `link "text"` | Controls |
| `item [icon i] "text"` | A row in a list |
| `message "From" "Subject" ["Body"]` | A message in an inbox |
| `progress "Label" from Entity.field of N` | A bar filled to the field's value out of N |
| `line "text"` | A line of terminal output |

### Without a look

Every actor still gets a place from its type (people and screens together, services in your system, external actors outside), an icon for its type, and a browser for a `ui` actor. Each hop carries its action as text, and a screen without a declared look shows the requirement sentence. A look adds to that; it never has to repeat it.

## 13. Grammar

The grammar below is in EBNF. `INDENT` and `DEDENT` mark a block of lines indented further than the header line before it. `NL` is the end of a line.

```
spec         = { declaration } ;
declaration  = system | version | purpose | actor | entity | rule | policy
             | invariant | quality | question | endpoint | flow | fixture
             | scenario | verify | look ;

system       = "system" STRING NL ;
version      = "version" WORD NL ;
purpose      = "purpose" STRING NL ;
actor        = "actor" ID actor_type STRING [ STRING ] NL ;
actor_type   = "person" | "ui" | "service" | "external" ;

entity       = "entity" ID [ STRING ] NL INDENT { field | moves } DEDENT ;
field        = ID ":" type [ "=" expr ] [ STRING ] NL
             | ID ":" type ":=" expr [ STRING ] NL ;
type         = "number" | "money" | "text" | "bool" | "uuid" | "date"
             | ID { "|" ID } ;
moves        = ID "moves" ID "->" ID { "|" ID } NL ;

rule         = "rule" ID STRING [ "when" expr ] NL ;
policy       = "policy" ID STRING "for" ID "when" expr NL ;
invariant    = "invariant" ID STRING "when" expr NL ;
quality      = "quality" ID ID STRING NL ;
question     = "question" ID STRING NL ;
endpoint     = "endpoint" method PATH "starts" ID { "|" ID CODE } NL ;
method       = "GET" | "POST" | "PUT" | "PATCH" | "DELETE" ;

flow         = "flow" ID STRING NL INDENT { header } block DEDENT ;
header       = ( "trigger" | "pre" | "post" ) STRING NL ;
block        = { step | if | on | question | ending } ;
step         = ID ":" ID "->" ID ":" ACTION { "|" note } NL ;
note         = PATHREF ( "=" | "+=" | "-=" ) expr
             | "rule" ID { "," ID }
             | "await" ID { "," ID }
             | "within" DURATION ;
if           = "if" expr [ STRING ] NL INDENT block DEDENT ;
on           = "on" ID [ STRING ] NL INDENT block DEDENT ;
ending       = "end" ID STRING NL | "goto" ID NL | "continue" NL ;

fixture      = "fixture" ID NL INDENT { PATHREF "=" expr NL } DEDENT ;
scenario     = "scenario" ID STRING NL INDENT { scline } DEDENT ;
scline       = "for" ID | "using" ID | "given" PATHREF "=" expr
             | "answer" ID "=" ID { "," ID } | "expect" ( "blocked" "by" ID { "," ID } | ID | expr ) ;
verify       = "verify" TARGET vmethod STRING result NL ;
vmethod      = "test" | "review" | "demo" | "monitor" | "inspection" ;
result       = "passed" | "failed" | "pending" ;

look         = "look" NL INDENT { look_line NL } DEDENT ;   (* lines in section 12 *)

expr         = orx ;
orx          = andx { "or" andx } ;
andx         = notx { "and" notx } ;
notx         = "not" notx | cmp ;
cmp          = sum [ ( "==" | "!=" | "<" | "<=" | ">" | ">=" ) sum ] ;
sum          = prod { ( "+" | "-" ) prod } ;
prod         = unary { ( "*" | "/" ) unary } ;
unary        = "-" unary | atom ;
atom         = NUMBER | STRING | "true" | "false" | PATHREF | ID | "(" expr ")" ;
```

Terminals: `ID` is a letter or `_` followed by letters, digits or `_`. `PATHREF` is `ID "." ID`. `STRING` is double-quoted text without escapes. `DURATION` is a number followed by `ms`, `s`, `m` or `h`. `CODE` is three digits. `ACTION` is any text up to the first `|` or the end of the line. `TARGET` is an ID or a requirement ID such as `FR-PlaceOrder.charge`.

## 14. Full example

This is the exact spec the playground loads. It compiles with no errors or warnings, and all six scenarios pass in simulation. Its evidence lines mark 10 requirements met, 4 not met, 1 pending and 3 simulated only.

```
# Flowspec 0.2 example: an online shop checkout

system "ShopLite Checkout"
version 0.2
purpose "Let a customer pay for the items in their cart and receive an order confirmation."

# ---------- Structure ----------
actor Customer   person    "Customer"         "Shopper buying items from the store"
actor WebApp     ui        "Web App"          "Storefront the customer uses"
actor Orders     service   "Order Service"    "Creates and tracks orders"
actor Inventory  service   "Inventory"        "Knows and reserves stock"
actor Payments   external  "Payment Gateway"  "Third party that charges cards"
actor Mailer     service   "Mailer"           "Sends transactional email"

entity Session "The customer's login session"
  signed_in : bool = true

entity Cart "Items the customer wants to buy"
  qty   : number = 2
  total : money = 15000

entity Stock "Stock for the items in the cart"
  on_hand  : number = 10
  reserved : number = 0
  free     : number := Stock.on_hand - Stock.reserved

entity Order "A customer's purchase"
  status   : NONE | PENDING | PAID | FAILED | CANCELLED = NONE
  status moves NONE -> PENDING
  status moves PENDING -> PAID | FAILED | CANCELLED
  total    : money = 0
  attempts : number = 0
  charged  : number = 0

# ---------- Constraints ----------
rule total_ok    "An order total must be greater than zero."          when Cart.total > 0
rule stock_ok    "Every item in the cart must be in stock."            when Stock.free >= Cart.qty
rule can_retry   "A customer may try at most 3 payments per order."    when Order.attempts < 3
rule token_only  "Card numbers are never stored, only the gateway token."

policy signed_in_only "Only a signed-in customer can check out."  for Customer when Session.signed_in

invariant no_oversell  "Reserved stock never exceeds stock on hand."  when Stock.reserved <= Stock.on_hand
invariant charge_once  "A card is charged at most once per order."    when Order.charged <= 1

quality Q1 performance   "95% of checkouts complete within 5 seconds."
quality Q2 availability  "Checkout is available 99.9% of each month."

question OQ1 "Do we keep the cart when an order is cancelled?"

# ---------- Contracts ----------
endpoint POST /checkout starts PlaceOrder | Paid 201 | EmptyCart 422 | OutOfStock 409 | PaymentFailed 402 | GatewayDown 503

# ---------- Behaviour ----------
flow PlaceOrder "Place an order"
  trigger "the Customer clicks Pay on the cart page"
  pre "the cart page is open"

  submit:  Customer -> WebApp   : submit the cart and payment details | rule token_only
  if not total_ok "The cart total is zero"
    refuse: WebApp -> Customer  : explain that an empty cart cannot be paid
    end EmptyCart "No order is created"

  create:  WebApp -> Orders     : create an order from the cart | Order.status = PENDING | Order.total = Cart.total
  if not stock_ok "An item is out of stock"
    cancel:     Orders -> WebApp    : cancel the order | Order.status = CANCELLED
    show_stock: WebApp -> Customer  : show which items are out of stock
    end OutOfStock "No order is placed and no money is taken"

  reserve: Orders -> Inventory  : reserve stock for every item | Stock.reserved += Cart.qty | within 1s
  charge:  Orders -> Payments   : charge the order total to the card | Order.attempts += 1 | await approved, declined, timeout | within 3s | rule can_retry

  on declined "The card is declined"
    decline: Orders -> WebApp   : report the decline reason
    if can_retry "The customer has payment attempts left"
      retry: WebApp -> Customer : ask for another payment method
      goto charge
    release: Orders -> Inventory : release the reserved stock | Stock.reserved -= Cart.qty
    fail:    Orders -> WebApp    : mark the order as failed | Order.status = FAILED
    end PaymentFailed "The order is failed and the stock is released"

  on timeout "The gateway does not answer within 3 seconds"
    release_t: Orders -> Inventory : release the reserved stock | Stock.reserved -= Cart.qty
    question OQ2 "Should a timed-out charge be checked with the gateway before the order is failed?"
    fail_t:    Orders -> WebApp    : mark the order as failed and ask the customer to try later | Order.status = FAILED
    end GatewayDown "The order is failed, no money is taken and the stock is released"

  paid:    Payments -> Orders   : confirm the payment | Order.status = PAID | Order.charged += 1
  email:   Orders -> Mailer     : request an order confirmation email
  send:    Mailer -> Customer   : send the order confirmation email | within 60s
  number:  Orders -> WebApp     : return the order number
  show:    WebApp -> Customer   : show the order confirmation page
  end Paid "The order is paid, stock is reserved and the customer has a confirmation"

# ---------- Examples ----------
fixture LowStock
  Stock.on_hand = 1

scenario HappyPath "Customer pays on the first try"
  expect Paid
  expect Order.status == PAID
  expect Stock.reserved == Cart.qty

scenario EmptyCart "Customer tries to pay for an empty cart"
  given Cart.total = 0
  expect EmptyCart
  expect Order.status == NONE

scenario OutOfStock "An item runs out before payment"
  using LowStock
  expect OutOfStock
  expect Order.status == CANCELLED

scenario RetryThenPay "First card is declined, the second works"
  answer charge = declined, approved
  expect Paid
  expect Order.attempts == 2

scenario ThreeDeclines "Every card is declined"
  answer charge = declined, declined, declined
  expect PaymentFailed
  expect Stock.reserved == 0

scenario GatewayDown "The gateway does not answer"
  answer charge = timeout
  expect GatewayDown
  expect Order.charged == 0

# ---------- Evidence (normally written by CI) ----------
verify HappyPath      test     "e2e/checkout.spec: pays and confirms"     passed
verify OutOfStock     test     "e2e/checkout.spec: out of stock"          passed
verify ThreeDeclines  test     "e2e/checkout.spec: declined three times"  failed
verify FR-PlaceOrder.send  monitor  "Mail delivery dashboard, p95 under 60s"  pending
verify charge_once    review   "Payment code review, PR 412"              passed
```

## 15. Limits and roadmap

Version 0.2 proves the model: one source, executable behaviour, many projections, evidence per requirement. It is not yet a production specification system.

### Known limits of 0.2

- One instance per entity. A run cannot hold two orders or a list of cart items.
- No parallel steps, joins or interrupts. Each run is a single path.
- No time. `within` and `timeout` are described, not simulated.
- Partial typing. Field assignments are checked; full expressions are not.
- One file. There are no imports or modules.
- Evidence is typed into the spec. It should come from CI.

### Roadmap

| Version | Theme | Additions |
| --- | --- | --- |
| 0.3 | Data | Collections and multiple instances (`each item in Cart.items`), create, update and delete commands, references between entities, full static typing, currency-safe money |
| 0.3 | Contracts | Request and response schemas on endpoints, event payloads, export to OpenAPI and JSON Schema |
| 0.4 | Concurrency and time | `parallel` blocks with joins, timers and deadlines, retries with backoff, compensation steps for sagas |
| 0.4 | People | Approvals, assigned roles, escalation and SLAs, flows that pause and resume |
| 0.5 | Analysis | Reachability of every step, dead ends, loop termination, model checking of invariants, generated scenarios that cover every branch |
| 0.5 | Toolchain | Multi-file specs, a command-line compiler, a language server for editors, a CI step that writes `verify` lines from test reports |
| Later | Projections | Export to Gherkin tests, LikeC4 or D2 diagrams and StrictDoc requirements; storyboard and mock UI views from the same trace; recorded video of a scenario |
| Later | Assisted authoring | Natural language to draft spec, always reviewed and compiled. An assistant may propose questions and missing branches, never silently change approved behaviour. |

### Change log

| Version | Changes |
| --- | --- |
| 0.2 | Look blocks for staging a spec when it plays, with icons from Solar, Lucide, Tabler and Logos; a behaviour revision that leaves the look out; `expect blocked by` for scenarios that show a rule or policy stopping a run |
| 0.2 | Stable step names and requirement IDs; indentation-based branches with `if`, `on`, `goto`, `continue`, `end`; executable rules; policies; invariants; derived fields; state machines; effects with `=`, `+=`, `-=`; `await` with answers; fixtures and scenarios with expectations; endpoints; questions; five-level requirement status |
| 0.1 | Actors, entities with enums, rules, quality, flows of steps, `alt` branches that end, `verify` with positional IDs |
