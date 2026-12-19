"""Supply manifests in sample-hold, CDAC, comparator order."""
import json
import sys
from mg.ams_examples import sar8

if __name__ == "__main__":
    print(json.dumps(sar8(*sys.argv[1:]), indent=2))
