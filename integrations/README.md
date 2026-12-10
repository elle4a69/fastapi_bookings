# Integrations (`integrations/`)

## 1. Purpose & Scope

The `integrations/` directory is a boundary and architectural-guardrail placeholder inside **FastAPI Bookings**.

- **Architectural Mandate**: FastAPI Bookings is the only application runtime. Its native SMS module (`app/services/sms/` and `frontend/src/pages/admin/sms/`) owns messaging, conversations, AI orchestration, arrivals, settings, and booking operations. **Do not add a copied Assistant UI runtime here.**
- **Read-Only Donor Rule**: The current Assistant UI GitHub project may be inspected externally as a read-only donor when a specific component or behavior needs to be ported into the native FastAPI Bookings SMS module.
- **Explicit Non-Goals**:
  - Must not host parallel web runtimes, copied third-party application servers, or duplicated messaging pipelines.
  - Must not store tenant credentials, database files, or live customer data.

---

## 2. Architecture & Key Files

```
integrations/
└── README.md    # Architectural boundary record and living documentation
```

- `README.md`: Authoritative architectural guardrail documenting why no secondary application runtime is permitted under `integrations/`.
- Native messaging ownership lives outside this directory in `app/services/sms/` (backend) and `frontend/src/pages/admin/sms/` (frontend).

---

## 3. Setup, Configuration & Dependencies

- **Runtime Dependencies**: None. This directory contains no executable packages, build targets, or background services.
- **Environment Variables**: None. All SMS, webhook, and external integration configuration belongs in the primary FastAPI Bookings application (`app/core/config.py` and `.env.example`).

---

## 4. Core Workflows & Contracts

### Porting Reference Behavior from External Donors
1. Inspect the external Assistant UI repository in read-only mode to identify the specific UI primitive, prompt pattern, or workflow needed.
2. Implement the behavior natively inside FastAPI Bookings (`app/services/sms/`, `app/api/routers/`, and `frontend/src/pages/admin/sms/`), adhering to tenant isolation and native authentication.
3. For one-time idempotent data migration from a reference Assistant UI repository into FastAPI Bookings tables, use `scripts/import_assistant_ui_data.py` rather than embedding runtime code under `integrations/`.

---

## 5. Data Safety & Isolation

- **Zero Runtime Surface**: Keeping `integrations/` free of executable code prevents unauthenticated shadow endpoints, duplicate webhook listeners, and cross-tenant data drift.
- **No Secrets or PII**: No `.env` files, API tokens, or customer records may be placed in this directory.

---

## 6. Known Issues, Edge Cases & Outstanding Work

- **Empty Subdirectory Hygiene**: Local untracked scratch folders (such as an empty `New folder/`) should not be committed; this directory should remain strictly documentation-only unless an approved architectural ADR introduces a scoped connector specification.

---

## 7. Verification & Testing Commands

```bash
# Verify living documentation compliance for integrations/README.md
python scripts/verify_living_docs.py --path integrations/README.md
```
