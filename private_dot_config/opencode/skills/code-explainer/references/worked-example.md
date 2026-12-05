# Worked example: a fictional multi-layer service with a god object

A full walkthrough of the five outputs on a **fictional** module,
`widget-relay`. Nothing here maps to a real project; names, line numbers and
counts are illustrative. Copy the *shape*, not the nouns.

`widget-relay` lets an app drive a peripheral. It has two backends: a **direct**
one that talks to the peripheral locally, and a **remote** one that talks over a
link owned by a separate broker service. The remote path is the interesting one
because it carries a session and an external dependency. The service side also
contains a **god object** (`WidgetHub`) that grew to do routing, link, session,
dispatch, scan, telemetry and config all at once — which is exactly what the
object trees below are meant to expose.

```
widget-relay/
├── bindings/     widget_ffi.cpp, Widget.java
├── client/       widget_manager.cpp, widget_proxy.cpp, widget_client_stub.cpp
├── contract/     iwidget_service.h, iwidget_reader.h, iwidget_client.h,
│                 iwidget_backend.h, *_stub.cpp
├── service/      widget_service.cpp, router_manager.cpp, widget_router.cpp,
│                 widget_hub.cpp          ← GOD OBJECT, ~4800 lines
│                 widget_facade.cpp,
│                 handler_cpu.cpp, handler_tag.cpp, handler_apdu.cpp
├── core/         widget_command.cpp, widget_worker.cpp, widget_scheduler.cpp
├── link/         direct_backend.cpp, remote_backend.cpp
├── persist/      config_store.cpp, param_loader.cpp
└── manifests/    widget.service.json
```

---

## 1. One call chain, end to end

Representative operation: "open a handle, then scan for a tag". This path
happens to cross the god object twice — once for routing, once for dispatch.

```
App             Widget.bind()                     ← declared in Widget.java:L1100+
   │
Binding         ffi_bind()                        ← bindings/widget_ffi.cpp; dispatch table
   │
Client lib      WidgetManager.getInstance()
   │            ── transport boundary: Proxy.send(code) ──► Stub.onRequest() ──
Service entry   WidgetService.createHandle()      ← service/widget_service.cpp:L148
   │            (permission check → find owner by id)
Router          WidgetRouter.createHandle()       ← service/widget_router.cpp:L27
   │
Facade          WidgetFacade.open() / scan()      ← service/widget_facade.cpp:L73
   │
God object      WidgetHub.openHandle()            ← service/widget_hub.cpp:L215
   │            (routing cluster → dispatch cluster)
   │            (enqueue Command → Worker drains queue)
Driver          DirectBackend / RemoteBackend     (IWidgetBackend)
   │
God object      WidgetHub.ensureSession()         ← service/widget_hub.cpp:L1900
   │            (link cluster → session cluster)      [remote path only]
   │
External dep    LinkClient → ILink → ILinkSession.send()
```

Boundaries you can point at: `send(code)` (transport), `selectBackend(mode)`
(driver selection), `ensureSession` (link→session), `session.send(msg)`
(external link). Each is a function where control leaves one layer and enters
the next.

---

## 2. Layers

| Layer | Files | One-line responsibility | Anchor |
| --- | --- | --- | --- |
| Language binding | `bindings/widget_ffi.cpp`, `Widget.java` | marshal app calls into native calls | `ffi_bind` L1100 |
| Client library | `client/widget_manager.cpp`, `widget_proxy.cpp` | reach the service, hold the proxy | `widget_manager.cpp:L29` |
| Transport contract | `contract/iwidget_*.h`, proxy/stub pairs | define the wire contract (command ids) | command-id enums |
| Service entry | `service/widget_service.cpp` | route requests, check permission, own lifecycle | `:L38`, `:L70` |
| Per-client router | `service/router_manager.cpp`, `widget_router.cpp` | one object per caller, own its handles | `widget_router.cpp:L27` |
| Business facade | `service/widget_facade.cpp`, `handler_*.cpp` | translate API → backend calls | `widget_facade.cpp:L73` |
| Backend core | `core/widget_command.cpp`, `widget_worker.cpp`, `widget_scheduler.cpp` | serialize access, run the worker | `widget_worker.cpp:L60` |
| God object | `service/widget_hub.cpp` | *everything* — see the cluster tree | `widget_hub.cpp:L215` |
| Driver / link | `link/direct_backend.cpp`, `remote_backend.cpp` | touch the peripheral or the broker | `remote_backend.cpp:L1911` |
| Persistence | `persist/config_store.cpp`, `param_loader.cpp` | load and cache device params | `config_store.cpp:L40` |
| External dependency | broker service link headers | discovery → session send | `ILink:L34` |

Grouping rule used: each row is one "reason to change". Note the god object row
— it is *listed* as a layer because it is the home of the real logic, but the
tree in §3 is where its mixed responsibilities get separated.

---

## 3. Object trees

### Client process

```
Widget.java (stateless)
 └─calls── WidgetManager (singleton)              [process]
             ├─holds── proxy_ : IWidgetService      [connection]
             ├─holds── client_ : WidgetClientStub   [process]
             └─holds── deathRecipient_              [process]
```

### Service process — the god object expanded

`WidgetHub` is the point of this example. A flat member list would hide the
seams, so its branches are drawn as **responsibility clusters**, each tagged
with its own lifetime:

```
WidgetService (entry component)                   [process]
 └─delegates── RouterManager (singleton)
                └─holds── WidgetRouter ×N              [entity: one per client]
                            ├─holds── proxy_ : IWidgetClient
                            ├─holds── clientDeathRecipient_
                            └─holds── WidgetFacade ×M   [connection: one per handle]
                                        ├─holds── handle_
                                        ├─holds── ScanTask
                                        ├─holds── subHandlers
                                        └─holds── listeners

WidgetHub (singleton, ~4800 lines)                [process]   "does everything"
 ├─ cluster routing        [entity]      clientTable, handleTable
 ├─ cluster link           [connection]  link_, linkState_, linkLock_
 ├─ cluster session        [session]     session_, sessionParams_, sessionLock_
 ├─ cluster dispatch       [process]     pendingQueue, sendingQueue, queueLock, worker
 ├─ cluster scan           [operation]   scanTask_, scanListeners_, scanLock_, stopScan_
 ├─ cluster telemetry      [process]     counters ×8, telemetryLock_
 └─ cluster config         [process]     configStore, paramCache
     │
     └─selects── DirectBackend / RemoteBackend
                     └─(remote only)── link_ → session_

WidgetCore (singleton)
 ├─holds── Worker pool
 └─holds── Scheduler
```

Ownership rule: `X` is created by `Y`, stored in `Y.z`, destroyed when `Y`
releases it. Concretely: `WidgetFacade` is created by
`WidgetRouter::createHandle`, stored in `handles_`, closed in `BeforeDestruct`;
the god object's `session_` is created in `WidgetHub::ensureSession` and dropped
in `disconnect`; `configStore` is loaded once in the `WidgetHub` constructor and
never released.

**The tree is the argument.** `WidgetHub` has seven lifetime clusters living in
one object, guarded by at least four locks (`linkLock_`, `sessionLock_`,
`queueLock_`, `scanLock_`, `telemetryLock_`). Seven clusters means seven
conceptual objects glued together. This is still *description*, not judgment —
but the tree shows the mixture instead of hiding it.

### Interfaces

| Interface | Anchor | Contract |
| --- | --- | --- |
| `IWidgetService` | `contract/iwidget_service.h` | entry: register / create handle / query |
| `IWidgetReader` | `contract/iwidget_reader.h` | one handle facade (many methods) |
| `IWidgetClient` | `contract/iwidget_client.h` | one method: `onEvent(int)` |
| `IWidgetBackend` | `contract/iwidget_backend.h` | HAL seam, one method per operation |
| `ILink` / `ILinkSession` | broker headers | discovery → session send |

`IWidgetBackend` is the seam that unifies direct and remote: both
`DirectBackend` and `RemoteBackend` implement it, and `selectBackend(mode)`
picks one.

---

## 4. State by first principles

For each object, ask: **what else is created and destroyed at the same moment as
this field?** The answers below group the states by that question, not by which
struct happens to hold them.

### WidgetManager (client, process-level)

| State | First-principle question | Lifetime |
| --- | --- | --- |
| `proxy_` | lives while the link to the service lives | connection |
| `client_` | lives as long as this process | process |
| `deathRecipient_` | lives as long as this process | process |

### WidgetRouter (service, one per client)

| State | First-principle question | Lifetime |
| --- | --- | --- |
| `id_` | identity of this caller | entity |
| `proxy_ : IWidgetClient` | reverse link to the client | entity |
| `clientDeathRecipient_` | cleanup when the client dies | entity |
| `handles_` | the handles this client owns | entity (container) |

### WidgetFacade (service, one per handle)

| State | First-principle question | Lifetime |
| --- | --- | --- |
| `handle_`, `isOpen_` | die when the handle closes | connection |
| `openMode_` | set at open, dies with the handle | connection |
| `waitForScan_`, `scanAndActivate_` | die when one scan ends | operation |
| `listener_`, `param_` | belong to one scan | operation |
| `scanTask_`, `scanLock_`, `scanCV_` | the machinery of one scan | operation |

### WidgetHub (service, the god object) — by cluster

This is the table that pays for the tree. Each cluster is a separate lifetime
that happens to share one object:

| Cluster | State | First-principle question | Lifetime |
| --- | --- | --- | --- |
| routing | `clientTable`, `handleTable` | registries that outlive every request | entity |
| link | `link_`, `linkState_`, `linkLock_` | die when the link to the broker dies | connection |
| session | `session_`, `sessionParams_`, `sessionLock_` | die when one session ends | session |
| dispatch | `pendingQueue`, `sendingQueue`, `queueLock`, `worker` | one entry per in-flight command; worker lives with process | request + process |
| scan | `scanTask_`, `scanListeners_`, `scanLock_`, `stopScan_` | die when one scan ends | operation |
| telemetry | `counters ×8`, `telemetryLock_` | accumulate for the life of the process | process |
| config | `configStore`, `paramCache` | loaded once, never released | process |

Structural finding (described, not judged): the dispatch cluster itself mixes
two lifetimes — the queues are `request`-scoped (one entry per command) while
the `worker` is `process`-scoped. That is the single most common way a god
object starts: two lifetimes that look related get merged, then a third, then a
fourth.

### RemoteBackend (service, driver)

| State | First-principle question | Lifetime |
| --- | --- | --- |
| `link_ : ILink` | lives while the link to the broker lives | connection |
| `session_ : ILinkSession` | lives while one session lives | session |
| `isScanning_`, `scanThread_` | the machinery of one scan | operation |
| `recvLock_`, `recvStatus_`, `recvDone_`, `buffer_` | one send/recv round trip | request |

Structural finding: the remote backend is the only object that carries a
**session** lifetime, because it is the only one with an external peer. The
direct backend has `link_`-equivalent state but no `session_` — that asymmetry
is exactly where the two backends differ.

### Lifetime table (all states collected)

| Lifetime | State | Lives in |
| --- | --- | --- |
| Process | service location, client identity, worker, telemetry, config, counters | `WidgetManager`, `WidgetService`, `RouterManager`, `WidgetHub` (dispatch/telemetry/config), backends |
| Connection | proxy/link, handle open state, open mode | `IWidgetService` proxy, `WidgetFacade`, `WidgetHub` (link), `ILink` |
| Session | `session_`, negotiated params | `WidgetHub` (session), `ILinkSession` |
| Operation | `waitForScan_`, `scanTask_`, `listener_`, `isScanning_`, `scanThread_`, cancel flags | `WidgetFacade`, `WidgetHub` (scan), `RemoteBackend` |
| Request | `recvStatus_`, `recvDone_`, `buffer_`, `Command`, `LinkMessage`, queue entries | backends, `WidgetHub` (dispatch), `WidgetCore` |
| Entity | per-client router, per-handle record, routing tables | `WidgetRouter`, `WidgetHub` (routing), `HandleStatus` |

The rule you used, stated once: **states created and destroyed together belong
in one object; states with different lifetimes belong in different objects.**
`WidgetHub` is the counter-example that proves the rule: six lifetime buckets
sitting in one object, and the tree in §3 is what makes that visible.

---

## 5. API by first principles

The same lens on signatures. For each parameter ask: *where did it come from,
who owns it, who validates/releases it.* Take four representative calls.

### `WidgetService.createHandle(devName, out handle)` — entry

| Parameter | Direction | Ownership | Lifetime | Who validates |
| --- | --- | --- | --- | --- |
| `devName` | in | borrowed | request | callee (must match a known backend) |
| `handle` | out | owned by caller | entity | callee produces, caller frees |

Reading: a pure request that mints an **entity**-lifetime resource. No ownership
transfer beyond the out-param.

### `WidgetReader.scan(param, listener, out result)` — facade

| Parameter | Direction | Ownership | Lifetime | Who validates |
| --- | --- | --- | --- | --- |
| `param` | in | borrowed | request | caller (timeout, mode) |
| `listener` | in | shared | operation | callee (fan-out target) |
| `result` | out | owned | request | callee |

Reading: the `listener` is the tell — it is `shared` and outlives the call, so
this is a **registration** that turns the call into an operation, not a one-shot
request. `param` and `result` live only for the call.

### `WidgetHub.openHandle(in devName, out handle, out session)` — god object

| Parameter | Direction | Ownership | Lifetime | Who validates |
| --- | --- | --- | --- | --- |
| `devName` | in | borrowed | request | callee |
| `handle` | out | owned by caller | entity | callee |
| `session` | out | shared | session | callee |

Reading: one call produces two values with **different lifetimes** (`entity` and
`session`). That is a signature-level symptom of the same mixture the tree shows
— a single entry point minting resources from two different clusters.

### `WidgetHub.ensureSession()` — god object

| Parameter | Direction | Ownership | Lifetime | Who validates |
| --- | --- | --- | --- | --- |
| (none) | — | — | — | — |
| returns `session_` | out | owned by hub | session | callee |

Reading: no parameters, but the *returned* value is the interesting one — it
carries a **session** lifetime, the only such lifetime in the module, because it
is the only value tied to an external peer. It is also the idempotent form:
repeated calls return the same session.

Rule applied: a signature is a contract about ownership and lifetime. The
`[in]`/`[out]` split and the borrowed/shared/owned tag tell you whether the call
is a pure request, a resource transfer, or a registration that outlives it. A
parameter that is both `[in]` and `[out]` is usually two concepts squeezed into
one — and an `[out]` pair with different lifetimes is usually two clusters
squeezed into one object.

---

## 6. Boilerplate vs logic

**Boilerplate (skim).** One shape repeated per method:

- `client/widget_proxy.cpp` — the same `send(code)` line appears 29 times
- `contract/` value objects and their marshalling
- `bindings/`, enum/const declarations, `widget.service.json`, build manifest

**Logic (read).** Code that decides:

- `service/widget_hub.cpp` (~4800 lines) — routing, link, session, dispatch,
  scan, telemetry, config; this is the god object and the bulk of the real logic
- `link/direct_backend.cpp` / `remote_backend.cpp` — protocol, session, async scan
- `service/widget_facade.cpp` (~1700 lines) — async scan, listener fan-out
- `service/widget_router.cpp` — per-client lifecycle, death cleanup
- `persist/config_store.cpp` — param loading

Counting stat that settles it: diffing the two backend files with type names
normalized gives ~1040 differing lines out of ~2216 — about half is the same
interface re-implemented, half is the real direct-vs-remote difference. The god
object is the opposite extreme: almost none of its 4800 lines is boilerplate,
which is why it is hard to review.

Rule applied: if a function's only description is "forward the arguments", it is
boilerplate; if it is "do X to Y", it is logic.
