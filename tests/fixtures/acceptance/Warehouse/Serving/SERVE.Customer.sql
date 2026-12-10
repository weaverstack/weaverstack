/*
Table ID: SERVE.Customer

Description: Customers, materialised in the Warehouse from the Lakehouse.

Lineage: $SRC.Customer

Primary key: CustomerId

Incremental: true

Notes: |
  Incremental, from a source that tracks its changes. Each load reads what the
  source wrote after this table's bookmark: the current rows written since are
  the candidates, and a key the source ended since, with no current row, is
  retired. A changed key has an ended row and a current one, so it is a
  candidate and never a retirement.
*/
declare @live datetime2(6) = '9999-12-31 23:59:59.999999';
declare @bookmark datetime2(6) = coalesce(
    (
        select b.[Bookmark datetime]
          from [_].[Bookmark] as b
         where b.[Item type] = 'Warehouse'
           and b.[Item name] = 'Serving'
           and b.[Schema name] = 'SERVE'
           and b.[Object name] = 'Customer'
    )
  , '1900-01-01'
);

select CustomerId, CustomerName
from [SRC].[Customer]
where row_update_datetime > @bookmark
  and row_delete_datetime = @live;

select distinct e.CustomerId
from [SRC].[Customer] as e
where e.row_delete_datetime > @bookmark
  and e.row_delete_datetime < @live
  and not exists (
        select 1
        from [SRC].[Customer] as c
        where c.CustomerId = e.CustomerId
          and c.row_delete_datetime = @live
      );
