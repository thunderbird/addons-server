ALTER TABLE files ADD INDEX files_status_version_idx (status, version_id),
    ALGORITHM=INPLACE, LOCK=NONE;
