import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent import config
from agent.db import Database, read_requests
from agent.evidence import EvidenceStore


@pytest.fixture(scope="session")
def evidence_store():
    return EvidenceStore(Database(config.DATASET))


@pytest.fixture(scope="session")
def samples():
    return {
        request.case_id: request
        for request in read_requests(config.DATASET / "sample_marketing_requests.csv")
    }
