#!/usr/bin/env python3
"""JobManager for managing multiple Job instances in AT-X Splitter.

This module provides the JobManager class that handles registration,
management, and lookup of Job objects with unique IDs.
"""

from __future__ import annotations

import uuid
from typing import Optional

from job import Job


class JobManager:
    """複数のJobを管理するクラス。

    Jobの登録・削除・検索を行い、一意なIDを使用してジョブを特定します。
    登録順序は保持され、同一Jobの二重登録を防ぎます。

    Attributes:
        _jobs: IDをキーとしたJobの辞書
        _order: 登録順序を保持するIDのリスト
    """

    def __init__(self) -> None:
        """JobManagerを初期化します。"""
        self._jobs: dict[str, Job] = {}
        self._order: list[str] = []

    def add(self, job: Job) -> str:
        """Jobを追加して一意なIDを返します。

        同一Jobオブジェクトの二重登録は防ぎますが、
        異なるJobインスタンスであれば同じ内容のJobを登録できます。

        Args:
            job: 追加するJobインスタンス

        Returns:
            追加されたJobに割り当てられた一意なID
        """
        # Check if the same instance is already registered (using `is` identity)
        for existing_id, registered_job in self._jobs.items():
            if registered_job is job:
                return existing_id

        # New instance: generate new UUID
        job_id = str(uuid.uuid4())
        job.id = job_id
        self._jobs[job_id] = job
        self._order.append(job_id)
        return job_id

    def remove(self, job_id: str) -> bool:
        """指定されたIDのJobを削除します。

        Args:
            job_id: 削除するJobのID

        Returns:
            削除に成功した場合True、存在しない場合はFalse
        """
        if job_id not in self._jobs:
            return False

        job = self._jobs[job_id]
        # Clear the job's ID to indicate it's no longer registered
        job.id = None
        del self._jobs[job_id]
        self._order.remove(job_id)
        return True

    def get(self, job_id: str) -> Optional[Job]:
        """指定されたIDのJobを取得します。

        Args:
            job_id: 取得するJobのID

        Returns:
            指定されたIDのJob、存在しない場合はNone
        """
        return self._jobs.get(job_id)

    def get_id(self, job: Job) -> Optional[str]:
        """JobのIDを取得します。

        登録済みのJobならそのIDを、未登録のJobならNoneを返します。

        Args:
            job: IDを取得したいJobインスタンス

        Returns:
            JobのID、または未登録の場合はNone
        """
        for job_id, registered_job in self._jobs.items():
            if registered_job is job:
                return job_id
        return None

    def all(self) -> list[Job]:
        """登録されているすべてのJobを登録順で取得します。

        返り値のリストはコピーであり、元のリストを直接変更しても
        JobManagerの内部状態には影響しません。

        Returns:
            Jobのリスト（登録順）
        """
        return [self._jobs[job_id] for job_id in self._order if job_id in self._jobs]

    def count(self) -> int:
        """登録されているJobの数を取得します。

        Returns:
            登録されているJobの総数
        """
        return len(self._jobs)

    def contains(self, job_id: str) -> bool:
        """指定されたIDのJobが登録されているかどうかを確認します。

        Args:
            job_id: 確認するJobのID

        Returns:
            Jobが登録されている場合True、存在しない場合はFalse
        """
        return job_id in self._jobs