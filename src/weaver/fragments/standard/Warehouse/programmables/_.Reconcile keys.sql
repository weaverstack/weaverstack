/*
Makes one table's primary key constraint and clustering match what
[_].[KeyDictionary] records for it.
`exec [_].[Reconcile keys] @object_name = 'Sales.Customer'` reads the object's
Primary key and Cluster by rows, reads the constraint and the clustering the
table has from the system views, and changes the table only where they
differ. `@item_name` omitted means recover it from [_].[Installation].

Every generated load procedure calls this first, so a load never writes into
a table whose key is missing or wrong. The call comes before the load opens a
transaction: a constraint changed inside a transaction that also writes rows
is many times slower.

Clustering. A Warehouse has no statement that alters a table's clustering, so
one transaction copies the table into one clustered as the row says, or not
clustered where the row's column set is empty, renames the table away and the
copy into its place, drops the table and adds the key constraint again. The
copy keeps every column as it was, identity and its values included. The swap
replaces the table's OneLake folder, so its Delta history starts again and
OneLake publishes it anew some tens of seconds later. A swap that fails rolls
back to the table as it was, `@repair_error` says why, and the load goes on:
clustering changes no row and no query result.

Primary key. The constraint is dropped where there is one and the declared
key is added, in one transaction. A failed repair raises 51040 and leaves the
table as it was, so the load writes nothing.

An object with no row of a type is left as it is in that respect. A declared
key cannot leave a table without a rebuild, and a deleted `Cluster by` header
says nothing about the table, so nothing is ever dropped because the
dictionary is silent. An object that is not a table here, such as a mirror's
view, is left alone too.

`@repaired` names what was changed: `clustering`, `primary key` or both.

The dictionary and the system views are each read into variables. Fabric
refuses a statement that joins a system view to a user table. The system
views are read through sp_executesql: a procedure whose own statements read
both a user table and a system view costs every call about 30 ms more, on
the paths that reach neither read as well.

Weaver-owned content. See src/weaver/fragments and the catalogue
reconciliation tests.
*/
create or alter procedure [_].[Reconcile keys]
    @object_name varchar(261)
  , @item_name varchar(128) = null
  , @repaired varchar(200) = null output
  , @repair_error varchar(4000) = null output
as
begin
    set nocount on;

    declare @weaver_unmatched nvarchar(2048) = null;
    declare @weaver_schema varchar(128) = null;
    declare @weaver_object varchar(128) = null;
    declare @weaver_schema_name nvarchar(300) = null;
    declare @weaver_table nvarchar(600) = null;
    declare @weaver_declared varchar(1000) = null;
    declare @weaver_cluster_rows int = 0;
    declare @weaver_cluster varchar(1000) = null;
    declare @weaver_installed nvarchar(max) = null;
    declare @weaver_constraint nvarchar(128) = null;
    declare @weaver_clustered nvarchar(max) = null;
    declare @weaver_key nvarchar(max) = null;
    declare @weaver_digest varchar(16) = null;
    declare @weaver_copy_name nvarchar(128) = null;
    declare @weaver_replaced_name nvarchar(128) = null;
    declare @weaver_statement nvarchar(max) = null;
    declare @weaver_failure nvarchar(2048) = null;

    set @repaired = null;
    set @repair_error = null;

    if charindex('.', @object_name) = 0
    begin
        set @weaver_unmatched = concat(@object_name, N' is not a Schema.Object name');
        throw 51030, @weaver_unmatched, 1;
    end;
    set @weaver_schema = substring(@object_name, 1, charindex('.', @object_name) - 1);
    set @weaver_object = substring(@object_name, charindex('.', @object_name) + 1, len(@object_name));
    set @weaver_schema_name = N'[' + replace(@weaver_schema, N']', N']]') + N']';
    set @weaver_table = @weaver_schema_name + N'.['
        + replace(@weaver_object, N']', N']]') + N']';

    if object_id(@weaver_table, 'U') is null
    begin
        return;
    end;

    if @item_name is null
    begin
        declare @weaver_installations int;
        select @weaver_installations = count(*)
             , @item_name = min([Item name])
          from [_].[Installation]
         where [Item type] = N'Warehouse'
           and [Target name] = db_name();
        if @weaver_installations <> 1
        begin
            set @weaver_unmatched = concat(
                N'the logical Weaver item for ', db_name(),
                N' is not unique in _.Installation; supply @item_name');
            throw 51030, @weaver_unmatched, 1;
        end;
    end;

    select @weaver_declared = max(case when [Key type] = N'Primary key' then [Column set] end)
         , @weaver_cluster_rows = sum(case when [Key type] = N'Cluster by' then 1 else 0 end)
         , @weaver_cluster = max(case when [Key type] = N'Cluster by' then [Column set] end)
      from [_].[KeyDictionary]
     where [Item type] = N'Warehouse'
       and [Item name] = @item_name
       and [Schema name] = @weaver_schema
       and [Object name] = @weaver_object
       and [Key type] in (N'Primary key', N'Cluster by');

    if @weaver_declared is null and coalesce(@weaver_cluster_rows, 0) = 0
    begin
        return;
    end;

    set @weaver_statement = N'select @constraint = max(k.name)
     , @installed = string_agg(convert(nvarchar(max), c.name), N'', '')
                    within group (order by ic.key_ordinal)
  from sys.key_constraints as k
  join sys.index_columns as ic
    on ic.object_id = k.parent_object_id
   and ic.index_id = k.unique_index_id
  join sys.columns as c
    on c.object_id = ic.object_id
   and c.column_id = ic.column_id
 where k.parent_object_id = object_id(@table, ''U'')
   and k.type = ''PK'';
select @clustered = string_agg(convert(nvarchar(max), c.name), N'', '')
                    within group (order by ic.data_clustering_ordinal)
  from sys.index_columns as ic
  join sys.columns as c
    on c.object_id = ic.object_id
   and c.column_id = ic.column_id
 where ic.object_id = object_id(@table, ''U'')
   and ic.data_clustering_ordinal > 0;';
    exec sys.sp_executesql @weaver_statement
       , N'@table nvarchar(600), @constraint nvarchar(128) output, @installed nvarchar(max) output, @clustered nvarchar(max) output'
       , @table = @weaver_table
       , @constraint = @weaver_constraint output
       , @installed = @weaver_installed output
       , @clustered = @weaver_clustered output;

    if coalesce(@weaver_cluster_rows, 0) > 0
        and coalesce(@weaver_clustered, N'') <> coalesce(@weaver_cluster, N'')
    begin
        -- The copy has no constraint, so it is given the declared key, or the
        -- one the table had where the dictionary declares none.
        set @weaver_key = coalesce(@weaver_declared, @weaver_installed);
        -- Both working names stay in the table's schema, since a rename
        -- cannot leave it, and inside T-SQL's 128-character limit.
        set @weaver_digest = lower(substring(
            convert(varchar(64), hashbytes('SHA2_256', lower(@object_name)), 2), 1, 16));
        set @weaver_copy_name = N'weaver_cluster_' + @weaver_digest;
        set @weaver_replaced_name = N'weaver_replaced_' + @weaver_digest;
        begin try
            begin transaction;
            -- The column set is the declared names joined by ", ", so each
            -- separator closes one bracketed name and opens the next.
            set @weaver_statement = N'create table ' + @weaver_schema_name
                + N'.[' + @weaver_copy_name + N']'
                + case when coalesce(@weaver_cluster, N'') = N'' then N''
                       else N' with (cluster by (['
                           + replace(replace(@weaver_cluster, N']', N']]'), N', ', N'], [')
                           + N']))' end
                + N' as select * from ' + @weaver_table + N';';
            exec sys.sp_executesql @weaver_statement;
            exec sp_rename @weaver_table, @weaver_replaced_name;
            set @weaver_statement = @weaver_schema_name + N'.[' + @weaver_copy_name + N']';
            exec sp_rename @weaver_statement, @weaver_object;
            set @weaver_statement = N'drop table ' + @weaver_schema_name
                + N'.[' + @weaver_replaced_name + N'];';
            exec sys.sp_executesql @weaver_statement;
            if @weaver_key is not null
            begin
                set @weaver_statement = N'alter table ' + @weaver_table
                    + N' add constraint [' + replace(N'PK_' + @weaver_object, N']', N']]') + N']'
                    + N' primary key nonclustered (['
                    + replace(replace(@weaver_key, N']', N']]'), N', ', N'], [')
                    + N']) not enforced;';
                exec sys.sp_executesql @weaver_statement;
            end;
            commit transaction;
            -- The copy takes the declared key, so a swap repairs a wrong one too.
            set @repaired = case
                when @weaver_declared is not null
                     and coalesce(@weaver_installed, N'') <> @weaver_declared
                then 'clustering, primary key' else 'clustering' end;
            if @weaver_key is not null
            begin
                set @weaver_installed = @weaver_key;
                set @weaver_constraint = N'PK_' + @weaver_object;
            end;
        end try
        begin catch
            if @@trancount > 0
            begin
                rollback transaction;
            end;
            set @repair_error = cast(concat(
                @object_name,
                case when coalesce(@weaver_cluster, N'') = N''
                     then N' could not have its clustering removed: '
                     else concat(N' could not be clustered by (', @weaver_cluster, N'): ') end,
                error_message()) as varchar(4000));
        end catch;
    end;

    if @weaver_declared is null or @weaver_installed = @weaver_declared
    begin
        return;
    end;

    begin try
        begin transaction;
        if @weaver_constraint is not null
        begin
            set @weaver_statement = N'alter table ' + @weaver_table
                + N' drop constraint [' + replace(@weaver_constraint, N']', N']]') + N'];';
            exec sys.sp_executesql @weaver_statement;
        end;
        set @weaver_statement = N'alter table ' + @weaver_table
            + N' add constraint [' + replace(N'PK_' + @weaver_object, N']', N']]') + N']'
            + N' primary key nonclustered (['
            + replace(replace(@weaver_declared, N']', N']]'), N', ', N'], [')
            + N']) not enforced;';
        exec sys.sp_executesql @weaver_statement;
        commit transaction;
        set @repaired = concat(@repaired + ', ', 'primary key');
    end try
    begin catch
        if @@trancount > 0
        begin
            rollback transaction;
        end;
        -- THROW reads % in its message as a format marker, so each is doubled.
        set @weaver_failure = replace(cast(concat(
            @object_name, N' could not be given its declared primary key (',
            @weaver_declared, N'): ', error_message()) as nvarchar(2048)),
            N'%', N'%%');
        throw 51040, @weaver_failure, 1;
    end catch;
end;
