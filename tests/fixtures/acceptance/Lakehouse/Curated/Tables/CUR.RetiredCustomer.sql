/*
Table ID: CUR.RetiredCustomer

Description: The customers a retirement event has withdrawn.

Lineage: $CUR.Event

Dependencies:
  - CUR.Event

Primary key: CustomerId

Notes: |
  What the retirement events say, as a table the assumption over
  CUR.Transaction can read. The Warehouse does not retire from it:
  SERVE.Customer takes what to retire from the rows CUR.Customer ended.

Schema:
  CustomerId: integer

Revision notes:
  - 2026-08-24 Created.
*/
select distinct cast(CustomerId as int) as CustomerId
from CUR.Event
where Kind = 'retired';
