import json

with open("data/raw/store_layout.json", "r") as f:
    layout = json.load(f)

# The billing counter is in the center of the camera view, not the top right corner!
new_billing_poly = [[400, 100], [1500, 100], [1500, 800], [400, 800]]

for cam in layout["stores"][0]["cameras"]:
    cam["zone_polygons"]["CASH_COUNTER"] = new_billing_poly
    cam["zone_polygons"]["BILLING"] = new_billing_poly

with open("data/raw/store_layout.json", "w") as f:
    json.dump(layout, f, indent=2)
