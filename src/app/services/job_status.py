from sqlalchemy import func, or_, select

from app.domain.enums import JobStatus
from app.persistence.models import Job


def retrying_jobs():
    return (Job.status == JobStatus.PENDING) & (Job.attempt_count > 0)


def problem_jobs():
    return or_(Job.status == JobStatus.FAILED, retrying_jobs())


def job_counts(session):
    counts = {status.value: 0 for status in JobStatus}
    counts.update(dict(session.execute(select(Job.status, func.count()).group_by(Job.status)).all()))
    counts["RETRYING"] = session.scalar(select(func.count()).select_from(Job).where(retrying_jobs()))
    return counts
