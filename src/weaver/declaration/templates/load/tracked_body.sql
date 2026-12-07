/*-- What this load will refuse, established before anything is changed --*/

-- Most loads refuse nothing, and one scan of staging proves it. Only a load
-- that may refuse a row builds the evidence of which rows and why.
if $reject_candidates
begin

-- Shaped from staging, so it holds the refused row itself.
create table $reject_table as
select
    __STAGING_SELECT_COLUMNS__
  , cast(N'' as varchar($reason_width)) as [$rejection_reason]
from $staging_table as s
where 1 = 0;

$reject_discovery

select @weaver_rows_rejected = count(*) from $reject_table;
$duplicate_key_count
end;
-- Nothing is written yet, so the target is left as it was.
$reject_refusal

/*-- Staging becomes the accepted incoming state --*/

$staging_purge

/*-- The rows this load will remove --*/

$delete_derivation

-- Counted before anything is written. The table keeps the rows it replaced
-- and removed, ended, and they take no part in any comparison: every read of
-- the target here is of its current rows.
select @weaver_target_rows = count(*)
from $target_table
where [Row delete datetime] = @weaver_live_datetime;

if @weaver_target_rows = 0
begin
    /*-- No current row: every accepted row is new --*/

    -- Nothing can be ended or compared, and the stability gate does not apply,
    -- so staging is written once, without a working copy. A key whose rows
    -- have all ended is new, and takes this load's instant.
    insert into $target_table (
        __SOURCE_COLUMNS__
      , [$signature_column]
      , [Row insert datetime]
      , [Row update datetime]
      , [Row delete datetime]
    )
    select
        __STAGING_SELECT_COLUMNS__
      , $signature_expression
      , @weaver_load_datetime
      , @weaver_load_datetime
      , @weaver_live_datetime
    from $staging_table as s;

    set @weaver_rows_inserted = @@rowcount;
end
else
begin
    /*-- The rows this load will write: new and changed, and nothing else --*/

    -- One statement that signs staging and reads the target takes seconds to
    -- compile against a new staging table, and two short ones do not. A large
    -- load signs as it reads rather than copying staging again.
    if @weaver_rows_read <= $signed_copy_rows
    begin
        create table $signed_table as
        select
            __STAGING_SELECT_COLUMNS__
          , $signature_expression as [$signature_column]
        from $staging_table as s;

        create table $upsert_table as
        select
            __QUERY_SELECT_COLUMNS__
          , q.[$signature_column]
          , case when $target_missing_predicate then cast(1 as int) else cast(0 as int) end as [$is_new_column]
          , t.[Row insert datetime] as [$current_insert_column]
        from $signed_table as q
        left join $target_table as t
            on $query_target_join
           and t.[Row delete datetime] = @weaver_live_datetime
        where
            $target_missing_predicate
            or q.[$signature_column] <> t.[$signature_column];

        drop table $signed_table;
    end
    else
    begin
        create table $upsert_table as
        select
            __QUERY_SELECT_COLUMNS__
          , q.[$signature_column]
          , case when $target_missing_predicate then cast(1 as int) else cast(0 as int) end as [$is_new_column]
          , t.[Row insert datetime] as [$current_insert_column]
        from (
            select
                __STAGING_SELECT_COLUMNS__
              , $signature_expression as [$signature_column]
            from $staging_table as s
        ) as q
        left join $target_table as t
            on $query_target_join
           and t.[Row delete datetime] = @weaver_live_datetime
        where
            $target_missing_predicate
            or q.[$signature_column] <> t.[$signature_column];
    end;

    $merge_uniqueness
    -- Counted before anything is written.
    select @weaver_prospective_updates = count(*) from $upsert_table where [$is_new_column] = 0;
    $prospective_deletes

    if @ignore_stability_threshold = 0 and @weaver_target_rows > 0
        and @weaver_target_rows >= $stability_rows
    begin
        -- Worded as the Delta gate words it, so one refusal reads the same
        -- whichever engine reported it.
        if @weaver_prospective_deletes * 100.0 / @weaver_target_rows > $delete_threshold
            set @weaver_error = 'delete of ' + cast(@weaver_prospective_deletes as varchar(20))
                + ' rows is '
                + cast(cast(@weaver_prospective_deletes * 100.0 / @weaver_target_rows
                    as decimal(18, 1)) as varchar(20))
                + '% of ' + cast(@weaver_target_rows as varchar(20))
                + ', over the $delete_threshold% threshold';
        else if @weaver_prospective_updates * 100.0 / @weaver_target_rows > $update_threshold
            set @weaver_error = 'update of ' + cast(@weaver_prospective_updates as varchar(20))
                + ' rows is '
                + cast(cast(@weaver_prospective_updates * 100.0 / @weaver_target_rows
                    as decimal(18, 1)) as varchar(20))
                + '% of ' + cast(@weaver_target_rows as varchar(20))
                + ', over the $update_threshold% threshold';

        -- A breach never writes. @ignore_stability_threshold is how to permit one.
        if @weaver_error is not null
        begin
            set @weaver_error = @weaver_error + '; the target was not modified';
            -- Assigned before the throw, and read only by a caller that asked for
            -- the refusal: an uncaught THROW returns no output values at all.
    $breach_result_assignment
            if @fault_tolerant = 0 and @return_refusal = 0
            begin
                -- THROW reads % as a format marker; doubled, each is raised as itself.
                set @weaver_error = replace(@weaver_error, '%', '%%');
                throw 51021, @weaver_error, 1;
            end;
            return;
        end;
    end;

    /*-- The target, once every gate has passed --*/

    -- One transaction: a key whose current row is ended has its new row by the
    -- commit, or keeps the row it had. Ended and new rows carry one instant.
    begin try
        begin transaction;

        -- A changed key's current row is ended. Its new row is inserted below.
        update c
        set c.[Row delete datetime] = @weaver_load_datetime
        from $target_table as c
        inner join $upsert_table as u on $target_upsert_join
        where u.[$is_new_column] = 0
            and c.[Row delete datetime] = @weaver_live_datetime;

        set @weaver_rows_updated = @@rowcount;

$end_removed

        -- A changed key's new row keeps its current row's insert datetime. A new
        -- key has none, a returning key among them, and takes this instant.
        insert into $target_table (
            __SOURCE_COLUMNS__
          , [$signature_column]
          , [Row insert datetime]
          , [Row update datetime]
          , [Row delete datetime]
        )
        select
            __UPSERT_SELECT_COLUMNS__
          , u.[$signature_column]
          , coalesce(u.[$current_insert_column], @weaver_load_datetime)
          , @weaver_load_datetime
          , @weaver_live_datetime
        from $upsert_table as u;

        -- A row was written for each new key and each changed key. The counts
        -- are of keys: a changed key is one update and no insert.
        set @weaver_rows_inserted = @@rowcount - @weaver_rows_updated;

        commit transaction;
    end try
    begin catch
        if @@trancount > 0 rollback transaction;
        throw;
    end catch;
end;

if @weaver_rows_rejected > 0 and @weaver_error is null
    set @weaver_error = cast(@weaver_rows_rejected as varchar(20))
        + ' of ' + cast(@weaver_rows_read as varchar(20))
        + ' $tolerated_message';
