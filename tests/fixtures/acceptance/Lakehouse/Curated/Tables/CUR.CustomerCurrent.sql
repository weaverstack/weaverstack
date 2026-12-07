/*
View ID: CUR.CustomerCurrent

Description: The current customers, named, without the rows a load has ended.

Lineage: $CUR.Customer

Dependencies:
  - CUR.Customer
*/
select
    CustomerId
  , CustomerName
from CUR.Customer
where row_delete_datetime = timestamp'9999-12-31 23:59:59.999999'
