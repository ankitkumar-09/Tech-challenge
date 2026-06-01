import json

cams = ["CAM_ENTRY_01", "CAM_FLOOR_01", "CAM_FLOOR_02", "CAM_BILLING_01", "CAM_BILLING_02"]
layout = {
  "stores": [{
    "store_id": "STORE_BLR_002",
    "open_hours": {"start": "10:00", "end": "22:00"},
    "zones": [
      {"zone_id": "ENTRY",               "zone_type": "entry"},
      {"zone_id": "BACK_WALL_SKINCARE",  "zone_type": "product"},
      {"zone_id": "FRAGRANCE_NAIL",      "zone_type": "product"},
      {"zone_id": "FOH_MAKEUP",          "zone_type": "product"},
      {"zone_id": "BOTTOM_WALL_MAKEUP",  "zone_type": "product"},
      {"zone_id": "CASH_COUNTER",        "zone_type": "billing"},
      {"zone_id": "BILLING",             "zone_type": "billing"}
    ],
    "cameras": []
  }]
}

polygons = {
    "ENTRY":              [[0,0],[500,0],[500,1080],[0,1080]],
    "BACK_WALL_SKINCARE": [[500,0],[1920,0],[1920,300],[500,300]],
    "FRAGRANCE_NAIL":     [[500,300],[900,300],[900,900],[500,900]],
    "FOH_MAKEUP":         [[900,300],[1920,300],[1920,900],[900,900]],
    "BOTTOM_WALL_MAKEUP": [[0,900],[1920,900],[1920,1080],[0,1080]],
    "CASH_COUNTER":       [[1500,0],[1920,0],[1920,300],[1500,300]],
    "BILLING":            [[1500,0],[1920,0],[1920,300],[1500,300]]
}

for i, cam in enumerate(cams):
    layout["stores"][0]["cameras"].append({
        "camera_id": cam,
        "clip_file": f"CAM {i+1}.mp4",
        "entry_line": {"start": [500, 0], "end": [500, 1080]},
        "zone_polygons": polygons
    })

with open("data/raw/store_layout.json", "w") as f:
    json.dump(layout, f, indent=2)

