#!/usr/bin/env python3
"""
Pathfinder2026 -- Autonomous Competition Run
============================================

Field layout (counter-clockwise from bottom-right):

    +-----------------------------------+
    | Area 3 (tag 584)   Area 2 (tag 583)|
    | Yellow blocks      Red blocks      |
    |                                   |
    | Area 4 (tag 585)   Area 1 (tag 582)|
    | DELIVERY ZONE      START / Blue   |
    +-----------------------------------+

Scoring goal (SCORING.md):
  - 10 pts per block fully inside delivery zone (Area 4)
  - +25 pts per complete color set (1 blue + 1 red + 1 yellow)
  - +10 pts per block delivered in fully autonomous mode
  - +5 pts  robot starts in Area 1 start square
  - +5 pts  robot returns to start square at end

Target: 1 blue + 1 red + 1 yellow -> 30 + 25 + 30 (auto bonus) = 85 pts
        plus start/return bonus = 95 pts

Route (one complete color set pass):
  1. START -- Area 1 (tag 582), blue blocks scattered nearby
  2. Pick up blue block  -> navigate to Area 4 (tag 585) -> drop
  3. Navigate to Area 2 (tag 583) -> pick up red block
  4. Navigate to Area 4 (tag 585) -> drop
  5. Navigate to Area 3 (tag 584) -> pick up yellow block
  6. Navigate to Area 4 (tag 585) -> drop
  7. Navigate back to Area 1 start square (tag 582) -> stop

Usage:
    cd /home/robot/pathfinder
    python3 run_competition.py

    # Dry-run: skip pickup/drop, just navigate the route:
    python3 run_competition.py --nav-only

Modules reused:
    robot.py              -- Robot hardware owner
    skills/strafe_nav.py  -- AprilTag navigation (StrafeNavigator)
    skills/zone584_nav.py -- Barrier-slalom navigation to tag 584
    skills/bump_grab.py   -- Scan -> drive -> pickup sequence
    skills/arm_control.py -- Named arm positions (drop, carry, etc.)
"""

import sys
import os
import time
import argparse

# -- Project root on path ------------------------------------------------------
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from robot import Robot
from skills.strafe_nav import StrafeNavigator
from skills.zone584_nav import Zone584Navigator
from skills.bump_grab import bump_grab
from lib.arm_positions import POS_CAMERA_FORWARD

# -- Tag IDs (FIELD_LAYOUT.md) -------------------------------------------------
TAG_START    = 582   # Area 1: start square / blue blocks (bottom-right)
TAG_RED      = 583   # Area 2: red block corner (top-right)
TAG_YELLOW   = 584   # Area 3: yellow block corner with barriers (top-left)
TAG_DELIVERY = 585   # Area 4: delivery zone (bottom-left)

# -- Approach distances (meters) -----------------------------------------------
# StrafeNavigator stops at 0.90 m by default; override for delivery zone so
# the robot gets close enough to place the block inside the taped area.
DELIVERY_APPROACH_M  = 0.70   # Stop closer at delivery to ensure block lands in zone
PICKUP_APPROACH_M    = 0.90   # Standard approach for pickup areas
RETURN_APPROACH_M    = 0.90   # Return-to-start approach

# -- Timing --------------------------------------------------------------------
NAV_TIMEOUT  = 45   # seconds per navigation leg
SETTLE_DELAY = 0.4  # brief pause between major actions

# -- Motor backup power / time -------------------------------------------------
BACKUP_POWER = 35
BACKUP_TIME  = 0.8   # seconds to back away from delivery zone after drop


# ===============================================================================
# Helper utilities
# ===============================================================================

def log(msg, level="INFO"):
    """Timestamped log line."""
    elapsed = time.time() - _run_start
    prefix = {
        "INFO":  "   ",
        "STEP":  ">> ",
        "OK":    "OK ",
        "WARN":  "!! ",
        "ERROR": "XX ",
    }.get(level, "   ")
    print("[%6.1fs] %s%s" % (elapsed, prefix, msg))


def nav_callback(tag_id, dist, angle, action):
    """Passed to navigators so progress prints during navigation."""
    dist_str  = ("%.2fm" % dist)  if dist  else "---"
    angle_str = ("%+.1fdeg" % angle) if angle else "---"
    log("tag%s %s %s  %s" % (tag_id or "?", dist_str, angle_str, action))



def arm_move(robot, position, duration_ms=800, label=""):
    """Move arm to a raw position list with optional label."""
    if label:
        log("Arm -> %s" % label)
    robot.board.set_servo_position(duration_ms, position)
    time.sleep(duration_ms / 1000.0 + 0.25)


def drop_block(robot):
    """
    Lower arm to place block gently inside delivery zone, open gripper, retract.

    Delegates to robot.arm.gentle_place() which is already tested and defined
    in lib/arm_positions.Arm -- no raw servo numbers needed here.
    """
    log("Placing block in delivery zone ...")
    robot.arm.gentle_place()
    log("Block placed", "OK")


def backup_from_zone(robot, secs=BACKUP_TIME, power=BACKUP_POWER):
    """Reverse away from delivery zone so arm clears the tape line."""
    log("Backing away from delivery zone ...")
    robot.drive(-power, -power, -power, -power)
    time.sleep(secs)
    robot.stop()
    time.sleep(SETTLE_DELAY)


# ===============================================================================
# Navigation helpers
# ===============================================================================

def nav_to_tag(nav, tag_id, robot, target_distance=None, label=""):
    """
    Search-then-navigate to a specific AprilTag.

    Uses StrafeNavigator.search_and_navigate() which first rotates to find
    the tag and then drives toward it with proportional control.

    Returns True on success, False on failure.
    """
    td = target_distance or PICKUP_APPROACH_M
    log("Navigating to tag %d (%.1fm)%s ..." % (
        tag_id, td, (" [%s]" % label) if label else ""))

    result = nav.search_and_navigate(
        target_id=tag_id,
        target_distance=td,
        search_timeout=15,
        nav_timeout=NAV_TIMEOUT,
        callback=nav_callback,
    )

    if result['success']:
        log("Reached tag %d at %.2fm, %+.1fdeg" % (
            tag_id, result['final_distance'], result['final_angle']), "OK")
        return True
    else:
        log("Navigation to tag %d failed: %s" % (tag_id, result['reason']), "WARN")
        return False


def nav_to_tag585_delivery(nav, robot):
    """Navigate to delivery zone (tag 585) and close enough to place block."""
    return nav_to_tag(nav, TAG_DELIVERY, robot,
                      target_distance=DELIVERY_APPROACH_M, label="DELIVERY")


def nav_through_584_barriers(robot):
    """
    Use Zone584Navigator (dedicated barrier-slalom module) to reach tag 584
    in Area 3 (yellow blocks, top-left corner with foam-cube barriers).

    Falls back to StrafeNavigator plain approach if Zone584Navigator fails.
    """
    log("Using Zone584Navigator for barrier slalom to tag 584 ...")
    zone_nav = Zone584Navigator(robot)
    result   = zone_nav.navigate(timeout=60, callback=nav_callback)

    if result['success']:
        log("Zone 584 reached via barrier slalom", "OK")
        return True

    log("Zone584Navigator failed (%s) -- falling back to StrafeNavigator" % result['reason'], "WARN")
    # Fallback: plain strafe approach (works if robot has clear line-of-sight)
    nav = StrafeNavigator(robot)
    return nav_to_tag(nav, TAG_YELLOW, robot, label="YELLOW FALLBACK")


# ===============================================================================
# Pick-up helpers  (one block per color)
# ===============================================================================

def pickup_blue(robot, nav_only=False):
    """
    Area 1 -- Blue block pickup.

    Blue blocks are scattered in the open area near the start square.
    The robot is already in Area 1 at the start, so we just scan locally
    before doing any AprilTag navigation.
    """
    log("--- BLUE BLOCK PICKUP (Area 1) ---", "STEP")
    if nav_only:
        log("[nav-only] Skipping blue pickup")
        return True

    # Blue blocks are right here in the start area -- scan and grab directly.
    arm_move(robot, POS_CAMERA_FORWARD, 800, "camera_forward")
    ok = bump_grab(robot, color='blue')

    if ok:
        log("Blue block picked up", "OK")
    else:
        log("Blue pickup failed -- continuing without blue block", "WARN")
    return ok


def pickup_red(robot, nav, nav_only=False):
    """
    Area 2 -- Red block pickup (top-right corner).

    Navigate to tag 583, then bump-grab a red block.
    """
    log("--- RED BLOCK PICKUP (Area 2, tag 583) ---", "STEP")

    reached = nav_to_tag(nav, TAG_RED, robot, label="RED AREA")
    if not reached:
        log("Could not reach red area -- skipping red block", "WARN")
        return False

    if nav_only:
        log("[nav-only] Skipping red pickup")
        return True

    robot.stop()
    time.sleep(SETTLE_DELAY)
    ok = bump_grab(robot, color='red')
    if ok:
        log("Red block picked up", "OK")
    else:
        log("Red pickup failed -- continuing without red block", "WARN")
    return ok


def pickup_yellow(robot, nav_only=False):
    """
    Area 3 -- Yellow block pickup (top-left corner, barrier slalom).

    Uses Zone584Navigator which handles the foam-cube barrier slalom.
    After arriving at the tag, bump-grab the nearest yellow block.
    """
    log("--- YELLOW BLOCK PICKUP (Area 3, tag 584) ---", "STEP")

    reached = nav_through_584_barriers(robot)
    if not reached:
        log("Could not reach yellow area -- skipping yellow block", "WARN")
        return False

    if nav_only:
        log("[nav-only] Skipping yellow pickup")
        return True

    robot.stop()
    time.sleep(SETTLE_DELAY)
    ok = bump_grab(robot, color='yellow')
    if ok:
        log("Yellow block picked up", "OK")
    else:
        log("Yellow pickup failed -- continuing without yellow block", "WARN")
    return ok


# ===============================================================================
# Delivery helper
# ===============================================================================

def deliver_block(robot, nav, color, nav_only=False):
    """
    Navigate to delivery zone (Area 4, tag 585) and drop the held block.

    A block scores 10 pts only if fully inside the taped zone at end of run.
    We drive close (DELIVERY_APPROACH_M) so the arm can place directly inside.
    """
    log("--- DELIVER %s BLOCK (Area 4, tag 585) ---" % color.upper(), "STEP")

    reached = nav_to_tag585_delivery(nav, robot)
    if not reached:
        log("Could not reach delivery zone -- block NOT delivered", "WARN")
        # Drive forward a little more as last resort
        robot.forward(30)
        time.sleep(0.5)
        robot.stop()

    if nav_only:
        log("[nav-only] Skipping drop")
        backup_from_zone(robot)
        return

    drop_block(robot)
    backup_from_zone(robot)
    log("%s block delivered to Area 4" % color.capitalize(), "OK")


# ===============================================================================
# Return to start
# ===============================================================================

def return_to_start(robot, nav):
    """
    Navigate back to Area 1 start square (tag 582) to claim the +5 bonus.

    The robot just needs to be FULLY INSIDE the start square at the buzzer.
    """
    log("--- RETURN TO START (Area 1, tag 582) ---", "STEP")

    reached = nav_to_tag(nav, TAG_START, robot,
                         target_distance=RETURN_APPROACH_M, label="START SQUARE")
    if reached:
        robot.stop()
        log("Returned to start square -- +5 bonus claimed", "OK")
    else:
        log("Could not return to start square -- bonus missed", "WARN")


# ===============================================================================
# One color-set pass
# ===============================================================================

def run_color_set_pass(robot, nav, pass_num, nav_only=False):
    """
    Execute one complete color-set pass:
      blue pickup -> deliver -> red pickup -> deliver -> yellow pickup -> deliver

    Returns a dict with True/False per color indicating what was picked up.
    """
    log("=== PASS %d START ===" % pass_num, "STEP")
    results = {'blue': False, 'red': False, 'yellow': False}

    # -- Blue ------------------------------------------------------------------
    got_blue = pickup_blue(robot, nav_only=nav_only)
    results['blue'] = got_blue
    if got_blue or nav_only:
        deliver_block(robot, nav, 'blue', nav_only=nav_only)

    # -- Red -------------------------------------------------------------------
    got_red = pickup_red(robot, nav, nav_only=nav_only)
    results['red'] = got_red
    if got_red or nav_only:
        deliver_block(robot, nav, 'red', nav_only=nav_only)

    # -- Yellow ----------------------------------------------------------------
    got_yellow = pickup_yellow(robot, nav_only=nav_only)
    results['yellow'] = got_yellow
    if got_yellow or nav_only:
        deliver_block(robot, nav, 'yellow', nav_only=nav_only)

    return results


# ===============================================================================
# Score estimator
# ===============================================================================

def estimate_score(all_pass_results, returned_to_start):
    """
    Estimate the final score from collected pass results.

    This is an estimate; the field judge tallies the actual score.
    Autonomous bonus (+10/block) is included because no human input was given.
    """
    total_blue   = sum(1 for r in all_pass_results if r.get('blue'))
    total_red    = sum(1 for r in all_pass_results if r.get('red'))
    total_yellow = sum(1 for r in all_pass_results if r.get('yellow'))
    total_blocks = total_blue + total_red + total_yellow

    complete_sets = min(total_blue, total_red, total_yellow)

    block_pts   = total_blocks * 10
    set_pts     = complete_sets * 25
    auto_pts    = total_blocks * 10   # each block delivered autonomously
    start_bonus = 5                    # robot started in Area 1 square
    return_bonus = 5 if returned_to_start else 0

    total = block_pts + set_pts + auto_pts + start_bonus + return_bonus

    log("")
    log("=== ESTIMATED SCORE ===")
    log("  Blue blocks delivered  : %d  x 10 = %d pts" % (total_blue,   total_blue   * 10))
    log("  Red blocks delivered   : %d  x 10 = %d pts" % (total_red,    total_red    * 10))
    log("  Yellow blocks delivered: %d  x 10 = %d pts" % (total_yellow, total_yellow * 10))
    log("  Complete color sets    : %d  x 25 = %d pts" % (complete_sets, set_pts))
    log("  Autonomous bonus       : %d  x 10 = %d pts" % (total_blocks, auto_pts))
    log("  Start square bonus     :           %d pts" % start_bonus)
    log("  Return-to-start bonus  :           %d pts" % return_bonus)
    log("  -----------------------------------------")
    log("  ESTIMATED TOTAL        :          %d pts" % total)
    log("")
    log("(Field judge tallies the actual score at end of run)")

    return total


# ===============================================================================
# Main entry point
# ===============================================================================

_run_start = time.time()


def parse_args():
    parser = argparse.ArgumentParser(
        description="Pathfinder2026 autonomous competition run"
    )
    parser.add_argument(
        '--nav-only', action='store_true',
        help="Navigate the route but skip all pickups/drops (testing only)"
    )
    return parser.parse_args()


def main():
    global _run_start
    _run_start = time.time()

    args = parse_args()

    print()
    print("=" * 60)
    print("  PATHFINDER 2026 -- AUTONOMOUS COMPETITION RUN")
    print("=" * 60)
    print("  Mode    : %s" % ("nav-only" if args.nav_only else "full autonomous"))
    print("  Stops   : when all 3 colors fail in the same pass")
    print("  Started : %s" % time.strftime("%H:%M:%S"))
    print("=" * 60)
    print()

    # -- Initialize hardware ---------------------------------------------------
    log("Initializing robot hardware ...")
    try:
        robot = Robot(enable_camera=True, enable_sonar=True)
    except Exception as exc:
        print("ERROR: Could not initialize robot: %s" % exc)
        sys.exit(1)

    robot.status()

    # Ensure arm starts in camera-forward position (sonar clear, camera sees tags)
    arm_move(robot, POS_CAMERA_FORWARD, 1000, "camera_forward (init)")
    time.sleep(0.5)

    # Create shared navigator (reused across all passes)
    nav = StrafeNavigator(robot)

    # -- Keep running passes until all 3 colors fail in the same pass ---------
    # That means the field is cleared (or no blocks are reachable).
    all_results = []
    pass_num = 0
    try:
        while True:
            pass_num += 1
            result = run_color_set_pass(
                robot, nav,
                pass_num=pass_num,
                nav_only=args.nav_only
            )
            all_results.append(result)
            log("Pass %d complete: blue=%s  red=%s  yellow=%s" % (
                pass_num,
                "yes" if result['blue']   else "no",
                "yes" if result['red']    else "no",
                "yes" if result['yellow'] else "no",
            ), "OK")

            # Stop when every color failed -- no more blocks to collect
            if not result['blue'] and not result['red'] and not result['yellow']:
                log("All 3 colors failed -- field cleared or no blocks reachable", "OK")
                break

        # -- Return to start for bonus -----------------------------------------
        returned = False
        try:
            return_to_start(robot, nav)
            returned = True
        except Exception as exc:
            log("Return-to-start failed: %s" % exc, "WARN")

        # -- Score summary -----------------------------------------------------
        estimate_score(all_results, returned)

    except KeyboardInterrupt:
        log("Run interrupted by operator (safety stop)", "WARN")
        log("NOTE: Autonomous bonus is voided for any block not yet placed.", "WARN")

    except Exception as exc:
        log("Unexpected error: %s" % exc, "ERROR")
        import traceback
        traceback.print_exc()

    finally:
        log("Stopping motors and shutting down ...")
        robot.shutdown()
        log("Run complete. Elapsed: %.1fs" % (time.time() - _run_start), "OK")
        print()


if __name__ == '__main__':
    main()
