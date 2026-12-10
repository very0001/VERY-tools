import argparse
from pathlib import Path
from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from .cloud import fit_landmarks,inspect_cloud,merge_cloud,move_cloud,remove_cloud_regions
from .common import json_read,write_json
from .composition import audit_composition
from .localization import audit_localization
from .octree import inspect_bt,patch_bt,voxelize_cloud
from .routes import audit_routes
from .rtab import audit_constraints, compare_databases, inspect_graph
from .visual_holdout import mask_visual_recording

XYZ = tuple[float,float,float]
Box = tuple[XYZ,XYZ]
Voxel = tuple[int,int,int]
Read = ToolAnnotations(readOnlyHint=True,openWorldHint=False)
Write = ToolAnnotations(readOnlyHint=False,destructiveHint=False,idempotentHint=False,openWorldHint=False)


def build_server(root: Path):
    root = root.resolve(strict=True)
    if not root.is_dir():
        raise ValueError('--root must be a directory')
    mcp = FastMCP('rtabmap_fix_mcp',instructions=(
        'Map processing is local to the configured root. Verify the scene, map frame and sensor evidence '
        'before applying an edit. Use new output names and qualify offline, localization and physical results.'))

    def path(value,output=False):
        entered = root / value
        if output:
            parent = entered.parent.resolve(strict=True)
            resolved = parent / entered.name
            if entered.is_symlink():
                raise ValueError('Choose a new output path instead of a symlink')
        else:
            resolved = entered.resolve(strict=True)
        if not resolved.is_relative_to(root):
            raise ValueError('Path falls outside the configured map workspace')
        if not output and not resolved.is_file():
            raise ValueError('Expected an input file inside the configured workspace')
        return resolved

    @mcp.tool(annotations=Read)
    def rtabmap_inspect_database(database: str, pair: tuple[int,int] | None=None,
                                 pose_prior_coverage: bool=False) -> dict[str,Any]:
        """Inspect RTAB-Map graph, observations, pose cache fingerprints and optional pair links. Enable pose_prior_coverage to check native self pose priors on cached positive nodes and compare stored float32 transforms."""
        return inspect_graph(path(database), pair, pose_prior_coverage=pose_prior_coverage)

    @mcp.tool(annotations=Read)
    def rtabmap_compare_databases(before: str, after: str) -> dict[str, Any]:
        """Compare finalized RTAB-Map files, aggregate graph and observation counts, and stored pose cache bytes. Node IDs can be remapped between files. Use separate localization and route checks."""
        return compare_databases(path(before), path(after))

    @mcp.tool(annotations=Read)
    def rtabmap_audit_constraints(database: str, review_json: str) -> dict[str, Any]:
        """Score reviewed relative pose measurements against a SHA-bound optimized pose cache, per region. Check that holdouts use distinct and spatially separate nodes. Does not establish image correspondence or navigation performance."""
        return audit_constraints(path(database), json_read(path(review_json)))

    @mcp.tool(annotations=Read)
    def rtabmap_audit_composition(database: str, composition_json: str) -> dict[str, Any]:
        """Audit a merged native RGB-D database against exact input databases and the original-to-native node mapping. Check mapped RGB-D payloads, cached coverage and observation gaps in each required capture window, retained neighbor links, and the presence of declared cross-section links. Report duplicate directed links between distinct nodes, which can prevent native loading. Read the per-window results even when the cached graph is connected. Use separate pose checks and native replays to verify localization."""
        return audit_composition(path(database), json_read(path(composition_json)), path)

    @mcp.tool(annotations=Write)
    def rtabmap_mask_visual_recording(
        database: str, expected_sha256: Annotated[str, Field(pattern="^[a-f0-9]{64}$")],
        map_ids: Annotated[list[int], Field(min_length=1, max_length=100)], output: str,
    ) -> dict[str, Any]:
        """Create a separate RTAB-Map RGB-D diagnostic database. Clear visual observations and descriptors from all native map IDs of the query recording, prune its unused words, and verify native nodes, links and optimized poses are unchanged. Report any original fitting or map-derived reference when using this visual holdout for offline comparisons."""
        return mask_visual_recording(path(database), expected_sha256, map_ids, path(output, True))

    @mcp.tool(annotations=Read)
    def rtabmap_audit_localization(
        database: str, run_identity: str, transcript: str, trajectory: str, references: str,
        max_position_error_m: Annotated[float, Field(gt=0)],
        max_vertical_error_m: Annotated[float, Field(gt=0)],
        max_frame_gap_s: Annotated[float, Field(gt=0)],
    ) -> dict[str, Any]:
        """Audit one offline RTAB-Map reprocess run against the exact native database SHA-256 and supplied timestamped XYZ references. Report verified visual loops, estimates carried from prior matches, position or height failures, unacquired frames, and unscored frames. Compare common timestamps with the same reference and limits. If a query recording contributed to the map or reference, retain the full replay and report scores around shared fit times separately. Keep repeated runs and their first-match times. Use separate timestamp-aligned ROS telemetry for subscription readiness, initial map correction, graph decisions, and cached-loop age."""
        return audit_localization(
            path(database), path(run_identity), path(transcript), path(trajectory), path(references),
            max_position_error_m=max_position_error_m,
            max_vertical_error_m=max_vertical_error_m,
            max_frame_gap_s=max_frame_gap_s,
        )

    @mcp.tool(annotations=Read)
    def cloud_inspect(ply: str) -> dict[str,Any]:
        """Report hash, point count, coordinate bounds and scalar properties of a vertex-only PLY."""
        return inspect_cloud(path(ply))

    @mcp.tool(annotations=Read)
    def cloud_fit_landmarks(source: list[XYZ], target: list[XYZ],
                            holdout_source: list[XYZ] | None=None,
                            holdout_target: list[XYZ] | None=None) -> dict[str,Any]:
        """Fit a rigid transform from source into base using paired, non-collinear XYZ landmarks in metres. Optionally score unseen pairs."""
        return fit_landmarks(source,target,holdout_source,holdout_target)

    @mcp.tool(annotations=Write)
    def cloud_supplement(base: str, patch: str, source_to_base: list[list[float]],
                         add_region_m: Box, min_distance_m: Annotated[float,Field(gt=0)],
                         output: str | None=None, protected_regions_m: list[Box] | None=None,
                         overlap_region_m: Box | None=None) -> dict[str,Any]:
        """Preview without output or append patch vertices in a base-frame box, excluding protected regions and points near existing geometry."""
        return merge_cloud(path(base),path(patch),path(output,True) if output else None,source_to_base,
                           add_region_m,min_distance_m,protected_regions_m or [],overlap_region_m)

    @mcp.tool(annotations=Write)
    def cloud_move_region(ply: str, output: str, region_m: Box, transform: list[list[float]]) -> dict[str,Any]:
        """Write a new PLY with a rigid edit to vertices inside the source-frame box, including rotation of point normals."""
        return move_cloud(path(ply),path(output,True),region_m,transform)

    @mcp.tool(annotations=Write)
    def cloud_remove_regions(ply: str, regions_m: list[Box], output: str | None=None,
                             protected_regions_m: list[Box] | None=None) -> dict[str,Any]:
        """Preview or remove confirmed ghost points inside source-frame boxes after subtracting protected boxes."""
        return remove_cloud_regions(path(ply),path(output,True) if output else None,
                                    regions_m,protected_regions_m or [])

    @mcp.tool(annotations=Read)
    def octomap_inspect(bt: str, keys: Annotated[list[Voxel],Field(max_length=500)] | None=None) -> dict[str,Any]:
        """Inspect binary OcTree resolution, SHA-256, and known occupancy. Optionally query signed finest-resolution keys and their centers."""
        return inspect_bt(path(bt),keys or [])

    @mcp.tool(annotations=Write)
    def octomap_voxelize(ply: str, output: str, resolution_m: Annotated[float,Field(gt=0)],
                         region_m: Box | None=None) -> dict[str,Any]:
        """Voxelize a vertex-only PLY into a new occupied-only OcTree. All unobserved voxels remain unknown."""
        return voxelize_cloud(path(ply),path(output,True),resolution_m,region_m)

    @mcp.tool(annotations=Write)
    def octomap_apply_patch(bt: str, spec_json: str, output: str | None=None) -> dict[str,Any]:
        """Preview or write a new binary OcTree using a hash-bound JSON list of evidenced before/after voxel states. Check the exact delta after readback."""
        return patch_bt(path(bt),path(output,True) if output else None,json_read(path(spec_json)))

    @mcp.tool(annotations=Write)
    def navigation_audit(map_file: str, config_file: str, route_plan_json: str,
                         planner_receipt_json: str, output: str | None=None) -> dict[str,Any]:
        """Audit captured paths against artifact hashes, endpoints, ordered stair gates and forbidden boxes. Optionally save a new JSON report."""
        report = audit_routes(path(map_file),path(config_file),json_read(path(route_plan_json)),
                              json_read(path(planner_receipt_json)))
        if output:
            write_json(path(output,True),report)
        return report

    return mcp


def main():
    parser=argparse.ArgumentParser(description='Local stdio MCP for point-cloud and OctoMap repair')
    parser.add_argument('--root',type=Path,required=True,help='Existing workspace containing inputs and output directories')
    args=parser.parse_args()
    build_server(args.root).run(transport='stdio')


if __name__=='__main__':
    main()
