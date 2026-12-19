"""Supply charge pump and VCO manifests."""
import json
import sys
from mg.ams_examples import pll

if __name__ == "__main__":
    print(json.dumps(pll(*sys.argv[1:]), indent=2))
