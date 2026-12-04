/*
Table ID: _.BuildPolicy

Description: >-
  Each build policy entry a Build applied, one row per object the entry named.
  A Build skips an entry recorded here, so a policy file passed to every
  deployment applies once per catalogue.

Lineage: >-
  Written by Weaver's own build when it installs a policy entry's work. Never
  authored, never projected from a declaration, never removed by a rebuild,
  and kept by unbind, so a policy's rebuild cannot run twice.

Dependencies: []

Static: true

Prohibit rebuild: true

Has load procedure: false

Primary key: Policy ID, Entry kind, Entry pattern, Item type, Item name, Schema name, Object name

Not null:
  - Policy signature
  - Applied datetime
  - Workflow ID

Schema:
  Policy ID: varchar(128)
  Entry kind: varchar(128)
  Entry pattern: varchar(1000)
  Item type: varchar(128)
  Item name: varchar(128)
  Schema name: varchar(128)
  Object name: varchar(128)
  Policy signature: varchar(128)
  Applied datetime: datetime2(6)
  Workflow ID: varchar(128)

Column notes:
  Policy ID: >-
    The id the policy file declares.
  Entry kind: >-
    Rebuild or No impact.
  Entry pattern: >-
    The regular expression the entry gives, as written.
  Item type: >-
    Logical Weaver item type of the object the entry named.
  Item name: >-
    Logical Weaver item name of the object the entry named.
  Schema name: >-
    The object's schema.
  Object name: >-
    The object's name.
  Policy signature: >-
    Content hash of every entry in the policy, so the same id with edited
    entries is refused.
  Applied datetime: >-
    When the Build that applied the entry installed it.
  Workflow ID: >-
    The workflow of the Build that applied the entry.
*/
select cast(null as varchar(128)) as [Policy ID]
     , cast(null as varchar(128)) as [Entry kind]
     , cast(null as varchar(1000)) as [Entry pattern]
     , cast(null as varchar(128)) as [Item type]
     , cast(null as varchar(128)) as [Item name]
     , cast(null as varchar(128)) as [Schema name]
     , cast(null as varchar(128)) as [Object name]
     , cast(null as varchar(128)) as [Policy signature]
     , cast(null as datetime2(6)) as [Applied datetime]
     , cast(null as varchar(128)) as [Workflow ID]
 where 1 = 0
