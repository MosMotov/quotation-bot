# Product identity scope

`KnowledgeProduct.identity_scope` stores explicit catalogue variant qualifiers independently of import versions. The `scoped_v2` identity key includes brand, MPN (or catalogue SKU fallback), model and normalized scope. Supplier SKU aliases still map through reviewed supplier identities.

- Scope includes installed CPU/RAM/storage/OS/warranty fields, explicit region/variant/bundle/configuration/condition keys, and selected installed hardware, edition, colour and demo attributes. The authoritative key policy is `services/identity_scope.py`.
- Missing values remain unknown. Missing `demo_unit` is not a claim of `false`; different explicit values cannot establish the same identity. Case and whitespace normalization does not invent equivalent regions or bundles.
- Prices, stock and descriptive wording do not define identity. Free-text descriptions mentioning a product remain suggestions until identity is established. Unrecognized qualifiers require policy extension or review; they are not inferred by an LLM during synchronization.
- Exact SKU disambiguation is permitted within an explicitly identical brand/MPN/model family. Conflicting unrelated identifiers or contradictory complete descriptions remain unresolved.
- On legacy reconciliation, an identity with one scope retains its ID and assertions. An identity covering multiple scopes gets separate linked identities; old assertions, supplier snapshots and quotation history stay intact. Manual mappings to the split identity must be reviewed again. New variants start independent research.
- Extractor and verifier receive scope; proposed facts still need source evidence and review. An identity match is not evidence that every datasheet specification applies to the variant.

The migration adds the JSONB column. Import synchronization and `python -m app.services.product_identity` reconcile links transactionally under the shared import lock. Back up identity/mapping state before an existing-inventory reconciliation. A schema downgrade does not reverse data reconciliation; preserve snapshots and historical assertions. Future changes to scope equivalence must use an explicit identity-policy revision and reconciliation, rather than silently changing existing stable IDs.

Current rollout evidence and outstanding overall requirements are in [the completion audit](SUPPLIER_FIRST_COMPLETION_AUDIT.md).
