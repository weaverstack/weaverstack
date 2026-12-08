/*
Table ID: _.KeyDictionary

Description: >-
  Declared keys, the primary key and any alternate keys, which say which
  column sets identify a row, and the columns a Table is clustered by. A
  Warehouse table's primary key is built as a constraint that is not
  enforced. A load makes the table's key and clustering match these rows
  before it writes. Alternate keys are not built. A key is identified by its
  own columns, so it needs no name.

Lineage: >-
  Projected from validated Weaver document declarations by Weaver's own
  build, and maintained only by the catalogue DML a build appends. Never
  populated by a load.

Dependencies: []

Static: true

Prohibit rebuild: true

Has load procedure: false

Primary key: Item type, Item name, Schema name, Object name, Key type, Column set

Not null:
  - Signature

Schema:
  Item type: varchar(128)
  Item name: varchar(128)
  Schema name: varchar(128)
  Object name: varchar(128)
  Key type: varchar(128)
  Column set: varchar(1000)
  Signature: varchar(128)

Column notes:
  Item type: >-
    Logical Weaver item type.
  Item name: >-
    Logical Weaver item name.
  Schema name: >-
    The object's schema.
  Object name: >-
    The object's name.
  Key type: >-
    Primary key, Unique or Cluster by.
  Column set: >-
    The columns, comma-separated in declared order. Empty for a Cluster by
    row that says the table is not clustered.
  Signature: >-
    Content hash of the object's source file, so a change can be detected.
*/
select cast(null as varchar(128)) as [Item type]
     , cast(null as varchar(128)) as [Item name]
     , cast(null as varchar(128)) as [Schema name]
     , cast(null as varchar(128)) as [Object name]
     , cast(null as varchar(128)) as [Key type]
     , cast(null as varchar(1000)) as [Column set]
     , cast(null as varchar(128)) as [Signature]
 where 1 = 0
