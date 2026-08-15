---
marp: true
theme: default
paginate: true
backgroundColor: #111827
color: #F9FAFB
style: |
  h1 { color: #3B82F6; }
  h2 { color: #60A5FA; }
  a { color: #93C5FD; }
  strong { color: #F87171; }
  li { margin-bottom: 15px; }
---

# Store Intelligence
**Bridging the Analytics Gap in Physical Retail**

An end-to-end CCTV-to-Analytics pipeline for offline retail stores.

---

## 🛑 The Problem

E-commerce stores know exactly how users navigate, what they view, and where they drop off. Physical stores **fly blind**. 

* Store managers struggle to accurately measure their **Offline Conversion Rate**.
* Walk-in counters cannot differentiate between **staff and customers**.
* No data on which store zones (Makeup, Skincare) have the highest **dwell time**.

---

## 💡 The Solution

**Store Intelligence** transforms existing raw CCTV footage into actionable, real-time business intelligence using advanced computer vision.

* No expensive specialized hardware required.
* Passive tracking via existing store cameras.
* Live "Google Analytics-style" web dashboard for store managers.

---

## 🚀 Key Innovations

1. **Staff vs Customer Segregation:** 
   Automatically filters out staff using HSV color heuristics so metrics remain 100% unskewed.
   
2. **Smart Session Tracking (Re-ID):** 
   Uses visual embeddings to recognize returning customers, ensuring accurate unique visitor counts without double-counting.

3. **Dynamic Zone Heatmaps:** 
   Custom ray-casting maps 2D video coordinates to physical store zones (e.g., Makeup) to measure exact dwell times.

---

## ⚙️ Technical Architecture

A highly optimized pipeline designed for edge deployment:

* **Vision Layer:** YOLOv8 (nano) + BoT-SORT multi-object tracking.
* **Data Layer:** Embedded **DuckDB** for blazing-fast columnar aggregations of high-frequency JSONL event streams.
* **Backend API:** **FastAPI** serving real-time analytics endpoints.
* **Live Dashboard:** Responsive Web UI with WebSocket support for instant KPI updates.

---

## 📊 The Live Dashboard

Empowering store managers with actionable data:

* **Live KPIs:** Unique Visitors, Staff Present, Queue Depth.
* **Offline Conversion Funnel:** Entry → Zone Browsing → Billing Queue → Purchase.
* **Zone Heatmaps:** Visualizes which aisles are engaging customers.
* **Anomaly Detection:** Real-time alerts for queue spikes or "dead zones".

---

## 🎯 North Star Metric

**Accurate Offline Store Conversion Rate**
*(Purchasing Visitors ÷ Total Unique Visitors)*

Every component in this pipeline is built to ensure this single metric is flawlessly accurate and deeply actionable.

---

# Thank You

**Built for the Purplle Tech Challenge**
Transforming the future of retail analytics.
