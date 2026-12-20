"""
What each tool does, stated as facts every MCP client can read.

Every published tool carries:

- the four standard MCP annotations (`readOnlyHint`, `destructiveHint`,
  `idempotentHint`, `openWorldHint`), always set explicitly, and
- a few EPLAN facts in the tool's `_meta`, under the key `canary-ecad/eplan`:

    changesProject   writes the open project (a client may back it up first)
    runsCode         runs scripts, actions or add-ins it is given
    changesEplan     changes EPLAN itself: settings, parts database, master
                     data, ribbon, workspace, loaded add-ins
    projectArgument  the argument that names the project the call acts on,
                     when the tool has one (for a client's typed confirmation)

These are facts, not policy: whether a client asks before a call is the
client's decision. The facts are written down by hand in TOOL_FLAGS, one line
per tool, so a diff shows exactly what changed. A tool missing from the table
fails test_tool_annotations_offline.py; tools.json (see tools/dump_tools.py)
is the published copy, attached to every release.

Flags, separated by spaces:

    read         only reads EPLAN, the parts database or the docs. It may be
                 combined with code/network when a read-only operation still
                 executes a script or reaches an external service. GUI and
                 selection changes are not read-only.
    project      changesProject
    code         runsCode
    eplan        changesEplan
    destructive  may delete or overwrite work, or is hard to undo
    idempotent   calling it twice with the same arguments does nothing more
    network      may interact with entities outside the local EPLAN project:
                 a remote service, a release download, or arbitrary code /
                 actions / add-ins that can reach outside EPLAN: openWorldHint

An empty string means: changes something outside the open project (writes an
export, a backup or a print) or opens, closes or checks it, without deleting
anything. Only tools flagged network talk to anything but the local EPLAN;
for every other tool openWorldHint is false.

A tool the table does not list may carry its own flags on the function:
func.__tool_flags__ = "project destructive". Generated tools use this (the
script-host library tools take theirs from the script's @writes header), and
so may modules whose tools come and go with their configuration. The table
wins when both say something.

Extension modules (EPLAN_MCP_EXTENSIONS) may declare their own table as
TOOL_FLAGS = {"function_name": "flags"}, or set __tool_flags__ on their
functions. An undeclared tool gets conservative annotations (may change the
project and EPLAN, run code, be destructive and interact with the open
world), never a silent read-only claim.
"""

import inspect

from mcp.types import ToolAnnotations

__all__ = [
    "META_KEY", "TOOL_FLAGS", "FLAGS", "annotate", "parse_flags",
    "title_for_tool", "annotations_to_dict", "risk_acknowledgements",
]

META_KEY = "canary-ecad/eplan"

FLAGS = frozenset({"read", "project", "code", "eplan", "destructive", "idempotent", "network"})

# Arguments that name the project a call acts on, in the order they are looked
# for. The first one a tool has is its projectArgument.
_PROJECT_ARGUMENTS = ("project_name", "project_path", "project")


def parse_flags(flags):
    """'project destructive' -> {'project', 'destructive'}; unknown flags raise."""
    words = set(flags.split())
    unknown = words - FLAGS
    if unknown:
        raise ValueError(f"unknown tool flags: {', '.join(sorted(unknown))}")
    if "read" in words and words & {"project", "eplan", "destructive"}:
        raise ValueError(f"a read tool cannot also change something: {flags!r}")
    return words


def _project_argument(func):
    if func is None:
        return None
    try:
        params = inspect.signature(func).parameters
    except (TypeError, ValueError):
        return None
    return next((name for name in _PROJECT_ARGUMENTS if name in params), None)


_TITLE_WORDS = {
    "aas": "AAS",
    "api": "API",
    "dataportal": "Data Portal",
    "dc": "DC",
    "dwg": "DWG",
    "dxf": "DXF",
    "dxfdwg": "DXF/DWG",
    "edz": "EDZ",
    "eec": "EEC",
    "ged": "GED",
    "nc": "NC",
    "partsmanagement": "Parts Management",
    "pdf": "PDF",
    "plc": "PLC",
    "pxf": "PXF",
    "ui": "UI",
    "3d": "3D",
}


def title_for_tool(tool_name):
    """Human-readable MCP title for a tool name.

    Titles are display metadata, not identifiers.  They are derived centrally
    so every built-in, extension and library-script tool has one without a
    second hand-maintained table that can drift from the registry.
    """
    name = str(tool_name)
    prefix = ""
    if name.startswith("eplan_"):
        prefix = "EPLAN "
        name = name[len("eplan_"):]
    elif name.startswith("aas_"):
        prefix = "AAS "
        name = name[len("aas_"):]
    words = []
    for word in name.split("_"):
        if not word:
            continue
        words.append(_TITLE_WORDS.get(word.lower(), word.capitalize()))
    return (prefix + " ".join(words)).strip() or str(tool_name)


def annotations_to_dict(annotations):
    """Serialise ToolAnnotations with MCP wire names."""
    if annotations is None:
        return None
    return {
        "title": annotations.title,
        "readOnlyHint": bool(annotations.read_only_hint),
        "destructiveHint": bool(annotations.destructive_hint),
        "idempotentHint": bool(annotations.idempotent_hint),
        "openWorldHint": bool(annotations.open_world_hint),
    }


def risk_acknowledgements(annotations, meta):
    """Risk tokens discovery callers must explicitly acknowledge.

    This is not human approval and does not pretend to be: it makes the
    classified risk visible in the generic ``eplan_tools_call`` arguments,
    instead of hiding a destructive/code/open-world operation behind an
    otherwise innocuous-looking meta-tool call.
    """
    if annotations is None:
        return ["changesProject", "changesEplan", "runsCode", "destructive", "openWorld"]
    facts = (meta or {}).get(META_KEY, {}) if isinstance(meta, dict) else {}
    tokens = []
    if facts.get("changesProject"):
        tokens.append("changesProject")
    if facts.get("changesEplan"):
        tokens.append("changesEplan")
    if facts.get("runsCode"):
        tokens.append("runsCode")
    if annotations.destructive_hint:
        tokens.append("destructive")
    if annotations.open_world_hint:
        tokens.append("openWorld")
    if not annotations.read_only_hint and not tokens:
        tokens.append("changesState")
    return tokens


def annotate(tool_name, func=None, table=None):
    """
    (ToolAnnotations, meta) for a tool. Unknown tools (typically extensions
    that declared no flags) get conservative annotations rather than none.
    `meta` is the tool's whole `_meta`: {META_KEY: facts}.
    """
    table = TOOL_FLAGS if table is None else table
    flags = table.get(tool_name)
    if flags is None:
        flags = getattr(func, "__tool_flags__", None)
    if flags is None:
        flags = "project code eplan destructive network"
    words = parse_flags(flags)
    read = "read" in words
    annotations = ToolAnnotations(
        title=title_for_tool(tool_name),
        readOnlyHint=read,
        destructiveHint="destructive" in words,
        # A read-only code/network operation is not automatically idempotent
        # in the protocol sense unless the table says so explicitly.  Plain
        # reads are idempotent.
        idempotentHint=("idempotent" in words or (read and not words & {"code", "network"})),
        openWorldHint="network" in words,
    )
    facts = {
        "changesProject": "project" in words,
        "runsCode": "code" in words,
        "changesEplan": "eplan" in words,
    }
    argument = _project_argument(func)
    if argument:
        facts["projectArgument"] = argument
    return annotations, {META_KEY: facts}


# fmt: off
TOOL_FLAGS = {
    "aas_export_part":                             "destructive idempotent",
    "aas_export_project":                          "destructive idempotent",
    "aas_import_parts":                            "eplan",
    "aas_inspect_package":                         "read",
    "eplan_action_catalog":                        "read",
    "eplan_action_describe":                       "read",
    "eplan_action_run":                            "project code destructive network",
    "eplan_api_describe":                          "read code idempotent",
    "eplan_api_types":                             "read code idempotent",
    "eplan_app_launch":                            "",
    "eplan_app_restart":                           "destructive",
    "eplan_app_shutdown":                          "destructive",
    "eplan_backup_masterdata":                     "destructive idempotent",
    "eplan_backup_project":                        "destructive idempotent",
    "eplan_calculate_cabinet_weight":              "project",
    "eplan_change_layer":                          "project",
    "eplan_check_pages":                           "",
    "eplan_check_parts":                           "",
    "eplan_check_project":                         "",
    "eplan_clean_workspace":                       "eplan destructive",
    "eplan_click_dialog_button":                   "eplan destructive",
    "eplan_close_pages":                           "idempotent",
    "eplan_close_project":                         "idempotent",
    "eplan_compress_project":                      "project destructive",
    "eplan_connect":                               "eplan network idempotent",
    "eplan_convert_base_projects":                 "project destructive",
    "eplan_correct_connections":                   "project",
    "eplan_create_copper_unfolds":                 "project",
    "eplan_create_drilling_views":                 "project",
    "eplan_create_graving_text":                   "project",
    "eplan_create_installation_space":             "project",
    "eplan_create_labels":                         "project",
    "eplan_create_model_views":                    "project",
    "eplan_dataportal_add_to_download_list":       "network idempotent",
    "eplan_dataportal_search_count":               "read network idempotent",
    "eplan_dataportal_api_find_parts":             "read network idempotent",
    "eplan_dataportal_api_search_parts":           "read network idempotent",
    "eplan_dataportal_api_get_part":               "read network idempotent",
    "eplan_dataportal_api_catalog":                "read network idempotent",
    "eplan_dataportal_api_download":               "network",
    "eplan_dataportal_api_download_list":          "network",
    "eplan_dc_export":                             "destructive idempotent",
    "eplan_dc_import":                             "project",
    "eplan_delete_device_list":                    "project destructive",
    "eplan_delete_representation_type":            "project destructive",
    "eplan_dialog_history":                        "read",
    "eplan_disconnect":                            "eplan idempotent",
    "eplan_dwg_inspect":                           "read",
    "eplan_edit_goto_device":                      "idempotent",
    "eplan_edit_open_layout_space":                "idempotent",
    "eplan_edit_open_page":                        "idempotent",
    "eplan_execute_custom_script":                 "project code destructive network",
    "eplan_execute_raw_action":                    "project code destructive network",
    "eplan_execute_script":                        "project code destructive network",
    "eplan_export_3d":                             "destructive idempotent",
    "eplan_export_connections":                    "destructive idempotent",
    "eplan_export_dc_article_data":                "destructive idempotent",
    "eplan_export_device_list":                    "destructive idempotent",
    "eplan_export_dwg_pages":                      "destructive idempotent",
    "eplan_export_dwg_project":                    "destructive idempotent",
    "eplan_export_dxf_pages":                      "destructive idempotent",
    "eplan_export_dxf_project":                    "destructive idempotent",
    "eplan_export_dxfdwg_pages_scheme":            "destructive idempotent",
    "eplan_export_dxfdwg_project_scheme":          "destructive idempotent",
    "eplan_export_functions":                      "destructive idempotent",
    "eplan_export_graphical_layer_table":          "destructive idempotent",
    "eplan_export_graphics_pages":                 "destructive idempotent",
    "eplan_export_graphics_project":               "destructive idempotent",
    "eplan_export_location_boxes":                 "destructive idempotent",
    "eplan_export_missing_translations":           "destructive idempotent",
    "eplan_export_nc_data":                        "destructive idempotent",
    "eplan_export_pages":                          "destructive idempotent",
    "eplan_export_parts_list":                     "destructive idempotent",
    "eplan_export_pdf_pages":                      "destructive idempotent",
    "eplan_export_pdf_project":                    "destructive idempotent",
    "eplan_export_pipeline_definitions":           "destructive idempotent",
    "eplan_export_potential_definitions":          "destructive idempotent",
    "eplan_export_production_data_ras_center":     "destructive idempotent",
    "eplan_export_production_data_smart_mounting": "destructive idempotent",
    "eplan_export_production_wiring":              "destructive idempotent",
    "eplan_export_pxf_project":                    "destructive idempotent",
    "eplan_export_ribbon_bar":                     "destructive idempotent",
    "eplan_export_segments_template":              "destructive idempotent",
    "eplan_export_settings":                       "destructive idempotent",
    "eplan_export_subproject":                     "destructive idempotent",
    "eplan_export_to_graphics":                    "destructive idempotent",
    "eplan_export_user_properties":                "destructive idempotent",
    "eplan_function_remove":                       "project destructive",
    "eplan_generate_cables":                       "project",
    "eplan_generate_connections":                  "project",
    "eplan_generate_macros":                       "project",
    "eplan_get_current_project":                   "read",
    "eplan_get_page_property":                     "read",
    "eplan_get_project_property":                  "read",
    "eplan_get_property":                          "read",
    "eplan_get_selected_pages":                    "read",
    "eplan_get_system_messages":                   "read",
    "eplan_import_3d":                             "project",
    "eplan_import_dc_article_data":                "project",
    "eplan_import_device_list":                    "project",
    "eplan_import_dwg_page":                       "project",
    "eplan_import_dxf_page":                       "project",
    "eplan_import_dxfdwg_files":                   "project",
    "eplan_import_graphical_layer_table":          "project",
    "eplan_import_parts_list":                     "project",
    "eplan_import_pdf_comments":                   "project",
    "eplan_import_preplanning_data":               "project",
    "eplan_import_pxf_project":                    "project",
    "eplan_import_ribbon_bar":                     "eplan destructive",
    "eplan_import_segments_template":              "project",
    "eplan_import_settings":                       "eplan destructive",
    "eplan_import_subproject":                     "project",
    "eplan_import_user_properties":                "project",
    "eplan_insert_3d_macro":                       "project",
    "eplan_insert_device":                         "project",
    "eplan_insert_model_view":                     "project",
    "eplan_insert_symbol_reference":               "project",
    "eplan_list_dialogs":                          "read",
    "eplan_list_enums":                            "read",
    "eplan_list_extensions":                       "read",
    "eplan_list_layers":                           "read",
    "eplan_list_report_templates":                 "read",
    "eplan_list_schemes":                          "read",
    "eplan_live_assign_cable_connections":         "project",
    "eplan_live_batch":                            "project destructive",
    "eplan_live_cables":                           "read",
    "eplan_live_check_page":                       "",
    "eplan_live_connect_pins":                     "project",
    "eplan_live_connect_pins_routed":              "project",
    "eplan_live_copy_pages_to_structure":          "project destructive",
    "eplan_live_create_page":                      "project",
    "eplan_live_create_project":                   "destructive",
    "eplan_live_create_report":                    "project",
    "eplan_live_find_placements":                  "read",
    "eplan_live_insert_macro":                     "project",
    "eplan_live_objects_edit":                     "project idempotent",
    "eplan_live_objects_read":                     "read",
    "eplan_live_panel_captions":                   "read",
    "eplan_live_place_cable_definition":           "project",
    "eplan_live_place_connected":                  "project",
    "eplan_live_place_connection_symbol":          "project",
    "eplan_live_place_corner":                     "project",
    "eplan_live_place_device":                     "project",
    "eplan_live_place_panel_item":                 "project",
    "eplan_live_place_plc_point":                  "project",
    "eplan_live_place_symbol":                     "project",
    "eplan_live_place_terminal":                   "project",
    "eplan_live_place_tnode":                      "project",
    "eplan_live_plc_io_list":                      "read",
    "eplan_live_project_templates":                "read",
    "eplan_live_query_functions":                  "read",
    "eplan_live_query_pages":                      "read",
    "eplan_live_read_check_messages":              "read",
    "eplan_live_read_connections":                 "read",
    "eplan_live_read_page":                        "read",
    "eplan_live_read_terminal_jumpers":            "read",
    "eplan_live_read_terminals":                   "read",
    "eplan_live_remove_placement":                 "project destructive",
    "eplan_live_render_page":                      "destructive idempotent",
    "eplan_live_report_types":                     "read",
    "eplan_live_routing_catalog":                  "read",
    "eplan_live_scale_text":                       "project",
    "eplan_live_set_connection_designations":      "project idempotent",
    "eplan_live_set_device_tag":                   "project idempotent",
    "eplan_live_set_function_text":                "project idempotent",
    "eplan_live_set_layer":                        "project idempotent",
    "eplan_live_set_panel_captions":               "project idempotent",
    "eplan_live_set_target_project":               "idempotent",
    "eplan_live_set_terminal_strip_definition":    "project idempotent",
    "eplan_live_symbol_catalog":                   "read",
    "eplan_live_terminal_strips":                  "read",
    "eplan_live_update_placement":                 "project idempotent",
    "eplan_live_verify_page":                      "read",
    "eplan_load_api_module":                       "code eplan destructive network",
    "eplan_load_api_module_net":                   "code eplan destructive network",
    "eplan_lock_unlock_all_objects":               "project code destructive network",
    "eplan_macrobox_restore":                      "project destructive",
    "eplan_masterdata_operation":                  "eplan destructive",
    "eplan_navigate_to_eec":                       "idempotent",
    "eplan_navigator_select":                      "idempotent",
    "eplan_open_project":                          "idempotent",
    "eplan_open_workspace":                        "idempotent",
    "eplan_parts_db_count":                        "read",
    "eplan_parts_db_create":                       "eplan",
    "eplan_parts_db_export_edz":                   "destructive idempotent",
    "eplan_parts_db_get_part":                     "read",
    "eplan_parts_db_list_product_groups":          "read",
    "eplan_parts_db_query":                        "read",
    "eplan_parts_db_update":                       "eplan destructive",
    "eplan_parts_restore":                         "project destructive",
    "eplan_partsmanagement_export":                "destructive idempotent",
    "eplan_partsmanagement_export_all":            "destructive idempotent",
    "eplan_partsmanagement_export_by_properties":  "destructive idempotent",
    "eplan_partsmanagement_import":                "eplan",
    "eplan_pathmap_get_common_paths":              "read",
    "eplan_pathmap_substitute":                    "read",
    "eplan_pdf_inspect":                           "read",
    "eplan_ping":                                  "read",
    "eplan_plc_export":                            "destructive idempotent",
    "eplan_plc_import":                            "project",
    "eplan_prepare_macros":                        "project",
    "eplan_preview_page":                          "idempotent",
    "eplan_print_pages":                           "",
    "eplan_print_project":                         "",
    "eplan_profile_forget":                        "destructive",
    "eplan_profile_get":                           "read",
    "eplan_profile_learn":                         "destructive",
    "eplan_profile_list":                          "read",
    "eplan_profile_suggest":                       "read",
    "eplan_project_management":                    "project destructive",
    "eplan_redraw_ged":                            "idempotent",
    "eplan_register_addon":                        "code eplan destructive network",
    "eplan_register_custom_property_editor":       "code eplan destructive network",
    "eplan_register_script":                       "code eplan destructive network",
    "eplan_remove_language":                       "project destructive",
    "eplan_remove_unnecessary_ndps":               "project",
    "eplan_remove_unused_user_properties":         "project eplan destructive",
    "eplan_renumber_cables":                       "project",
    "eplan_renumber_connections":                  "project",
    "eplan_renumber_devices":                      "project",
    "eplan_renumber_pages":                        "project",
    "eplan_renumber_terminals":                    "project",
    "eplan_restore_masterdata":                    "eplan destructive",
    "eplan_restore_project":                       "destructive",
    "eplan_ribbon_catalog":                        "read",
    "eplan_run_project_action":                    "project code destructive network",
    "eplan_save_workspace":                        "destructive idempotent",
    "eplan_scratch_project_create":                "",
    "eplan_scratch_project_discard":               "destructive",
    "eplan_scratch_project_list":                  "read",
    "eplan_script_cancel":                         "idempotent",
    "eplan_script_hello":                          "code idempotent",
    "eplan_script_host_install":                   "network destructive idempotent",
    "eplan_script_list":                           "read",
    "eplan_script_offline_stop":                   "idempotent",
    "eplan_script_run":                            "project code destructive network",
    "eplan_script_status":                         "read",
    "eplan_search_all_properties":                 "read",
    "eplan_search_devices":                        "read",
    "eplan_search_page_data":                      "read",
    "eplan_search_project_data":                   "read",
    "eplan_search_text":                           "read",
    "eplan_select_device":                         "idempotent",
    "eplan_select_part":                           "",
    "eplan_servers":                               "eplan idempotent",
    "eplan_set_page_property":                     "project idempotent",
    "eplan_set_parts_data_source":                 "eplan idempotent",
    "eplan_set_project_language":                  "project idempotent",
    "eplan_set_project_property":                  "project idempotent",
    "eplan_set_project_setting":                   "project idempotent",
    "eplan_set_property":                          "project idempotent",
    "eplan_set_setting":                           "eplan idempotent",
    "eplan_settings_get_bool":                     "read",
    "eplan_settings_get_double":                   "read",
    "eplan_settings_get_int":                      "read",
    "eplan_settings_get_string":                   "read",
    "eplan_settings_list_children":                "read",
    "eplan_settings_set_bool":                     "eplan idempotent",
    "eplan_settings_set_double":                   "eplan idempotent",
    "eplan_settings_set_int":                      "eplan idempotent",
    "eplan_settings_set_string":                   "eplan idempotent",
    "eplan_start_ged_interaction":                 "",
    "eplan_status":                                "read",
    "eplan_switch_project_type":                   "project destructive",
    "eplan_synchronize_project":                   "project",
    "eplan_test":                                  "code destructive",
    "eplan_topology_operation":                    "project",
    "eplan_translate_project":                     "project",
    "eplan_ui_dismiss_watch_start":                "project eplan destructive network",
    "eplan_ui_dismiss_watch_stop":                 "idempotent",
    "eplan_ui_drive":                              "project eplan destructive network",
    "eplan_unite_net_definition_points":           "project",
    "eplan_unregister_addon":                      "code eplan destructive network",
    "eplan_unregister_script":                     "code eplan destructive network",
    "eplan_update_detail_engineering":             "project",
    "eplan_update_macros":                         "project",
    "eplan_update_model_view_pages":               "project",
    "eplan_update_reports":                        "project",
    "eplan_update_segments_filling":               "project",
    "eplan_upgrade_projects":                      "project destructive",
    "eplan_verify_actions":                        "read code idempotent",
    "eplan_versions":                              "read",
    # Discovery mode only (EPLAN_MCP_MODE=discovery): eplan_tools_call runs
    # any other tool by name, so it carries the facts of the worst one.
    "eplan_tools_search":                          "read",
    "eplan_tools_describe":                        "read",
    "eplan_tools_call":                            "project code eplan destructive network",
    # Sandboxed code mode: calls registered tools with per-call risk checks.
    "eplan_run_code":                              "project code eplan destructive network",
}
# fmt: on
