"""Exercise DB permission failure inside the disposable non-root smoke container."""

import json
import os
import stat
import urllib.error
import urllib.request


def request(path):
    try:
        response = urllib.request.urlopen("http://127.0.0.1:8000" + path, timeout=5)
    except urllib.error.HTTPError as error:
        response = error
    with response:
        return response.status, response.read().decode()


def value(text, name):
    return next(
        float(line.split()[-1])
        for line in text.splitlines()
        if line.startswith(name + " ")
    )


def main():
    assert os.getuid() == 10001, "Use the application user in the disposable container"
    assert request("/ready")[0] == 200
    descriptor = os.open("/data/auctions.db", os.O_RDONLY | os.O_NOFOLLOW)
    mode = stat.S_IMODE(os.fstat(descriptor).st_mode)
    try:
        os.fchmod(descriptor, 0)
        assert request("/health")[0] == 200
        assert request("/ready")[0] == 503
        code, metrics = request("/metrics")
        assert code == 200 and value(metrics, "auction_database_ready") == 0
        assert 'auction_database_problem{reason="permissions"} 1.0' in metrics
        assert not any(
            line.startswith("auction_sold_lots ") for line in metrics.splitlines()
        )
    finally:
        os.fchmod(descriptor, mode)
        os.close(descriptor)
    assert request("/ready")[0] == 200
    assert value(request("/metrics")[1], "auction_database_ready") == 1
    print(
        json.dumps(
            {
                "status": "passed",
                "fault": "permissions",
                "ready_during_fault": 503,
                "ready_after_recovery": 200,
                "original_mode_restored": True,
            }
        )
    )


if __name__ == "__main__":
    main()
