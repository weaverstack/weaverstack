declare @weaver_cluster_error nvarchar(2048);

;with described as (
    select
        coalesce(nullif(c.name, ''), concat('Column', c.column_id)) as column_name,
        t.name as system_type_name,
        c.max_length,
        c.precision,
        c.scale
    from tempdb.sys.columns as c
    inner join tempdb.sys.types as t on t.user_type_id = c.user_type_id
    where c.[object_id] = object_id($temp_object_literal)
),
mapped as (
    select
        d.column_name,
        $type_case as warehouse_type
    from described as d
    cross apply (
        select lower(d.system_type_name) as base_type
    ) as bt
),
cluster_columns as (
$cluster_columns_cte
)
select top (1)
    @weaver_cluster_error = concat(
        $cluster_by_literal, N' names ', m.column_name,
        N', and a Warehouse cannot cluster by its type, ', m.warehouse_type,
        N'. Name a column of another type, or remove ', m.column_name,
        N' from ', $cluster_by_literal
    )
from mapped as m
inner join cluster_columns as cc
    on cc.column_name = m.column_name collate Latin1_General_BIN2
-- A Warehouse clusters by neither these types nor any (max) length.
where m.warehouse_type in (N'bit', N'uniqueidentifier')
    or m.warehouse_type like N'varbinary%'
    or m.warehouse_type like N'%(max)'
order by
    m.column_name;

if @weaver_cluster_error is not null
begin
    throw 51008, @weaver_cluster_error, 1;
end;
