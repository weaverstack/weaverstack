/*
Makes one table's primary key constraint match its declaration.
`exec [_].[Reconcile keys] @object_name = 'Sales.Customer'` reads the key
[_].[KeyDictionary] records for Sales.Customer, reads the constraint the table
has from the system views, and changes the table only where they differ: the
constraint is dropped where there is one, and the declared key is added, in
one transaction. `@item_name` omitted means recover it from [_].[Installation].

Every generated load procedure calls this first, so a load never writes into
a table whose key is missing or wrong. The call comes before the load opens a
transaction: a constraint changed inside a transaction that also writes rows
is many times slower.

An object with no primary key row is left as it is, whatever constraint it
has. A declared key cannot leave a table without a rebuild, so nothing is
ever dropped because the dictionary is silent. An object that is not a table
here, such as a mirror's view, is left alone too.

The dictionary and the system views are each read into variables. Fabric
refuses a statement that joins a system view to a user table. The system
views are read through sp_executesql: a procedure whose own statements read
both a user table and a system view costs every call about 30 ms more, on
the paths that reach neither read as well.

A failed repair raises 51040 and leaves the table as it was.

Weaver-owned content. See src/weaver/fragments and the catalogue
reconciliation tests.
*/
create or alter procedure [_].[Reconcile keys]
    @object_name varchar(261)
  , @item_name varchar(128) = null
as
begin
    set nocount on;

    declare @weaver_unmatched nvarchar(2048) = null;
    declare @weaver_schema varchar(128) = null;
    declare @weaver_object varchar(128) = null;
    declare @weaver_table nvarchar(600) = null;
    declare @weaver_declared varchar(1000) = null;
    declare @weaver_installed nvarchar(max) = null;
    declare @weaver_constraint nvarchar(128) = null;
    declare @weaver_statement nvarchar(max) = null;
    declare @weaver_failure nvarchar(2048) = null;

    if charindex('.', @object_name) = 0
    begin
        set @weaver_unmatched = concat(@object_name, N' is not a Schema.Object name');
        throw 51030, @weaver_unmatched, 1;
    end;
    set @weaver_schema = substring(@object_name, 1, charindex('.', @object_name) - 1);
    set @weaver_object = substring(@object_name, charindex('.', @object_name) + 1, len(@object_name));
    set @weaver_table = N'[' + replace(@weaver_schema, N']', N']]') + N'].['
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

    select @weaver_declared = max([Column set])
      from [_].[KeyDictionary]
     where [Item type] = N'Warehouse'
       and [Item name] = @item_name
       and [Schema name] = @weaver_schema
       and [Object name] = @weaver_object
       and [Key type] = N'Primary key';

    if @weaver_declared is null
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
   and k.type = ''PK'';';
    exec sys.sp_executesql @weaver_statement
       , N'@table nvarchar(600), @constraint nvarchar(128) output, @installed nvarchar(max) output'
       , @table = @weaver_table
       , @constraint = @weaver_constraint output
       , @installed = @weaver_installed output;

    if @weaver_installed = @weaver_declared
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
        -- The column set is the declared names joined by ", ", so each
        -- separator closes one bracketed name and opens the next.
        set @weaver_statement = N'alter table ' + @weaver_table
            + N' add constraint [' + replace(N'PK_' + @weaver_object, N']', N']]') + N']'
            + N' primary key nonclustered (['
            + replace(replace(@weaver_declared, N']', N']]'), N', ', N'], [')
            + N']) not enforced;';
        exec sys.sp_executesql @weaver_statement;
        commit transaction;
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
