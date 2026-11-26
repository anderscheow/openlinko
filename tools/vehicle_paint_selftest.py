#!/usr/bin/env python3
"""Checks that the owner's paint colour is read from CarLinko's vehicle object, never guessed,
and that /api/summary serves it as `vehicle.color`."""
import json
import os
import sys
import unittest
from unittest.mock import patch
sys.path.insert(0, os.path.dirname(__file__))
import server
import vehicle_paint


def renders(name):
    return {"Front": f"https://cdn.example/{name}-front.png",
            "Side": f"https://cdn.example/{name}-side.png",
            "Top": f"https://cdn.example/{name}-top.png"}


def entry(colour, name):
    return {"vehicleColor": colour, "vehicleImgConfig": renders(name)}


class PaintTest(unittest.TestCase):
    def test_one_listed_colour_is_the_cars(self):
        # The shape the vendor app logged for a white J5: one entry, renders as an object.
        v = {"vehicleImgConfig": json.dumps(renders("white")), "vehicleImgConfigs": [entry("F8F8F8", "white")]}
        self.assertEqual(vehicle_paint.paint(v), "#F8F8F8")

    def test_one_listed_colour_needs_no_matching_render(self):
        v = {"vehicleImgConfigs": [entry("F8F8F8", "white")]}
        self.assertEqual(vehicle_paint.paint(v), "#F8F8F8")

    def test_several_colours_are_told_apart_by_the_cars_own_render(self):
        v = {"vehicleImgConfig": json.dumps(renders("green")),
             "vehicleImgConfigs": [entry("F8F8F8", "white"), entry("2E7D4F", "green"), entry("101010", "black")]}
        self.assertEqual(vehicle_paint.paint(v), "#2E7D4F")

    def test_one_shared_view_is_enough_to_match(self):
        own = {"Front": renders("green")["Front"]}
        v = {"vehicleImgConfig": json.dumps(own),
             "vehicleImgConfigs": [entry("F8F8F8", "white"), entry("2E7D4F", "green")]}
        self.assertEqual(vehicle_paint.paint(v), "#2E7D4F")

    def test_several_colours_with_no_matching_render_is_unknown(self):
        v = {"vehicleImgConfig": json.dumps(renders("red")),
             "vehicleImgConfigs": [entry("F8F8F8", "white"), entry("2E7D4F", "green")]}
        self.assertIsNone(vehicle_paint.paint(v))

    def test_several_colours_with_no_render_of_its_own_is_unknown(self):
        v = {"vehicleImgConfigs": [entry("F8F8F8", "white"), entry("2E7D4F", "green")]}
        self.assertIsNone(vehicle_paint.paint(v))

    def test_both_lists_and_configs_may_arrive_as_json_strings(self):
        v = {"vehicleImgConfig": json.dumps(renders("green")),
             "vehicleImgConfigs": json.dumps([
                 {"vehicleColor": "F8F8F8", "vehicleImgConfig": json.dumps(renders("white"))},
                 {"vehicleColor": "2E7D4F", "vehicleImgConfig": json.dumps(renders("green"))}])}
        self.assertEqual(vehicle_paint.paint(v), "#2E7D4F")

    def test_an_entry_with_a_bad_colour_is_not_a_candidate(self):
        # The bad one is dropped first, so the single good entry is the car's.
        v = {"vehicleImgConfigs": [entry("not-a-colour", "white"), entry("2E7D4F", "green")]}
        self.assertEqual(vehicle_paint.paint(v), "#2E7D4F")

    def test_nothing_usable_is_unknown_and_never_raises(self):
        for v in ({}, {"vehicleImgConfigs": None}, {"vehicleImgConfigs": []}, {"vehicleImgConfigs": "{"},
                  {"vehicleImgConfigs": {"vehicleColor": "F8F8F8"}}, {"vehicleImgConfigs": ["F8F8F8"]},
                  {"vehicleImgConfigs": [entry(None, "white")]}, {"vehicleImgConfig": "{", "vehicleImgConfigs": 3}):
            with self.subTest(v=v):
                self.assertIsNone(vehicle_paint.paint(v))

    def test_hex_is_normalised_and_strict(self):
        self.assertEqual(vehicle_paint.hex_colour("f8f8f8"), "#F8F8F8")
        self.assertEqual(vehicle_paint.hex_colour(" #2e7d4f "), "#2E7D4F")
        for bad in (None, 0xF8F8F8, "", "F8F8F", "F8F8F8F", "F8F8F8FF", "GGGGGG", "#12345", "red"):
            with self.subTest(bad=bad):
                self.assertIsNone(vehicle_paint.hex_colour(bad))


class ServedTest(unittest.TestCase):
    def creds(self, vehicle):
        patcher = patch.object(server, "_creds", lambda: {"vehicle": vehicle})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_stored_colour_is_served_as_vehicle_color(self):
        self.creds({"plate": "X", "model": "Tiggo 7", "vin": "V", "color": "#2e7d4f"})
        self.assertEqual(server._vehicle()["color"], "#2E7D4F")

    def test_a_car_captured_before_the_colour_existed_serves_null(self):
        self.creds({"plate": "X", "model": "Tiggo 7", "vin": "V"})
        self.assertIsNone(server._vehicle()["color"])

    def test_a_hand_edited_colour_that_is_not_one_serves_null(self):
        self.creds({"model": "Tiggo 7", "color": "green"})
        self.assertIsNone(server._vehicle()["color"])

    def test_no_vehicle_at_all_still_serves_the_other_fields(self):
        patcher = patch.object(server, "_creds", lambda: {})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.assertEqual(server._vehicle(), {"plate": "—", "model": "EV", "vin": "—", "color": None})

    def test_the_demo_car_is_white(self):
        self.assertEqual(server.demo_summary()["vehicle"]["color"], "#F8F8F8")


if __name__ == "__main__":
    unittest.main()
