"""Print the dac8 composition for a generated physical views manifest."""
import json
import sys
from mg.ams_examples import dac8

if __name__ == "__main__":
    print(json.dumps(dac8(sys.argv[1]),indent=2))
