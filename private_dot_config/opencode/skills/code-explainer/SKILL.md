---
name: code-explainer
description: >-
  Explain a codebase or module by function. Invoke only when the user explicitly
  mentions "code-explainer".
---

# Code Explainer

Explain a module so that a reader who has never seen it can name every moving
part, say what each part owns, and say which states live and die together. You
**explain**; you do not judge. No adjectives, no refactor advice.

The output is five things, in this order:

1. **Layers** — group the files by responsibility, not by directory.
2. **Object trees** — annotate who holds whom, and with what verb.
3. **State by first principles** — for every member, ask what else lives and
   dies with it, and label its lifetime.
4. **Lifetime table** — collect the states into the buckets from step 3.
5. **API by first principles** — for every parameter, ask where it came from,
   who owns it, and who validates/releases it.

## 1. Layers

A layer is a responsibility, not a directory. Two directories doing one job are
one layer; one directory doing two jobs is two layers. For service-shaped code
the layers usually run:

```
binding → client → transport boundary → service entry → router → business → backend core → driver/link
```

State each layer's one-line responsibility, and anchor it at a `file:line`.
Group by "what would change together", so a reader can hold one layer in their
head at a time.

## 2. Object trees

Show containment as indented trees. Every edge carries the verb that connects
them. Pick the verb that names the actual relationship — group them by kind:

- **Ownership:** `holds` (owns as a field), `creates` (constructs it), `owns`
  (sole owner, destroys it), `contains` (aggregate), `manages` (pool/lifecycle).
- **Reference:** `references` (points at, does not own), `borrows`, `aliases`,
  `points-to`, `uses` (transient).
- **Derivation:** `extends` (subclass), `implements` (interface), `decorates`,
  `wraps`, `proxies`.
- **Interaction:** `calls`, `invokes`, `delegates-to`, `notifies`, `observes`,
  `subscribes`, `handles` (callback target), `dispatches-to`.
- **Structure:** `groups` (collection), `indexes`, `maps-to`, `keyed-by`.

Use exactly one verb per edge, and use it consistently across the whole
document. Annotate each object with its lifetime tag (see §4) and a
one-sentence responsibility.

```
Owner (singleton)                 [process]   one sentence
 └─holds── PerClient ×N           [entity]    one sentence
             ├─holds── Proxy
             └─holds── Facade ×M  [connection]
```

### God objects

Real code often has one object that holds several unrelated lifetimes. Do not
flatten it into a member list — a flat list hides the seams. Draw its branches
as **responsibility clusters**, each tagged with its own lifetime:

```
WidgetHub (singleton, ~4800 lines)   [process]   "does everything"
 ├─ cluster routing        [entity]      clientTable, handleTable
 ├─ cluster link           [connection]  link_, linkState_
 ├─ cluster session        [session]     session_, sessionParams_
 ├─ cluster dispatch       [process]     pendingQueue, worker
 ├─ cluster scan           [operation]   scanTask_, scanListeners_
 └─ cluster telemetry      [process]     counters ×8
```

The tree becomes the argument: an object with six lifetime clusters is six
objects glued together, guarded by as many locks. You are still describing, not
judging — but you *show* the mixture instead of hiding it. This is the main
reason to draw a tree rather than list members.

Rule: if you cannot say who creates and who destroys an object, you have not
understood it yet. Go read the code again.

## 3. State by first principles

This is the core of the explanation. For every field in every object, do not
ask "which struct holds it". Ask:

> **What else is created and destroyed at the same moment as this field?**

Group the answers by lifetime, not by struct. States that are born and die
together belong in one object; states with different lifetimes belong in
different objects. When two fields share a lifetime but sit in different
objects, or one object mixes several lifetimes, say so — that is a structural
finding, and naming it is the whole point. (Describe it; do not judge it.)

Read the members with this lens, and you will recognize the same shape in the
next codebase.

## 4. Lifetime

Every state gets one bucket:

| Lifetime | Lives as long as | Typical home |
| --- | --- | --- |
| **Process** | the process | singletons, registries, counters |
| **Connection** | one link to a peer/service | connection object, open flags |
| **Session** | one negotiated session | session handle, negotiated params |
| **Operation** | one multi-step job (scan, batch, transaction) | job object, worker thread, listeners |
| **Request** | one send/recv round trip | seq id, condition variable, buffer |
| **Entity** | one instance of a domain object | per-client / per-device record |

Present it as a table:

| Lifetime | State | Lives in |
| --- | --- | --- |
| Process | registry, counters | `Manager` |
| Operation | worker, listener, cancel flag | `Facade` |
| Request | seq id, condvar, recv buffer | `Backend` |

## 5. API by first principles

Apply the same lens to function signatures. For every parameter, do not ask
"what type is it". Ask:

> **Where did this value come from, who owns it, and who is responsible for
> validating and releasing it?**

Then annotate each parameter with the answers, grouped by role:

- **Origin / direction:** `[in]` caller-supplied, `[out]` callee-produced,
  `[in,out]` both. A parameter that is both is usually two concepts squeezed
  into one.
- **Ownership:** `borrowed` (caller keeps it alive), `owned` (callee takes it),
  `shared` (ref-counted / sptr), `transferred`. This is the same ownership
  question as §2, applied to arguments.
- **Lifetime:** the value's own bucket from §4 — does it outlive the call, or
  only the call? A buffer valid only during the call is `request`; a handle
  that outlives it is `connection` or `entity`.
- **Responsibility:** who validates it (`caller` vs `callee`), who frees it,
  and what the return code means (`ErrCode` vs a business `result` out-param —
  two channels: transport status and domain outcome).

Present signatures in a table:

| Parameter | Direction | Ownership | Lifetime | Who validates |
| --- | --- | --- | --- | --- |
| `param` | in | borrowed | request | caller |
| `listener` | in | shared | operation | callee |
| `handle` | out | owned | entity | callee |

The point: a signature is a contract about lifetime and ownership. Reading the
parameters with these four questions tells you whether the call is a pure
request, a resource transfer, or a registration that outlives the call.

## Boilerplate vs logic

Split the files into two buckets and say which to skim and which to read:

- **Boilerplate (skim):** one shape repeated per method — marshalling, proxy/
  stub pairs, value objects, binding shims, enums, build/manifest files. Prove
  it by counting: "the same `send(code)` line appears 29 times here".
- **Logic (read):** code that decides — protocol frames, state machines,
  concurrency, error/recovery, routing.

Rule: if a function can only be described as "forward the arguments", it is
boilerplate; if it is "do X to Y", it is logic.

## Discipline

- Cite `file:line` for every structural claim. The reader must be able to
  re-run your trace.
- One end-to-end call chain, drawn as a top-down arrow chain, with each
  boundary named at the point you can point at in code (a send/cast/dispatch/
  `write`/`fetch`).
- One sentence per object; if you need "and" to join two unrelated verbs, the
  object has two responsibilities — split it into two lines.
- One edge verb per relationship, used consistently everywhere in the answer.
- Trees and chains are plain indented text, so they survive copy-paste.

See `references/worked-example.md` for a full worked example: a fictional
multi-layer service traced end to end.
