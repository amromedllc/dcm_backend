from ninja.errors import HttpError

from .models import RolePermission, User


def resolve_permission_organization(request):
    """Facility (Organization) that owns role-permission rows for this request.

    Privileges are facility-scoped. Prefer the login tenant from the JWT so
    TPMS users (who often have ``user.organization=None``) still read/write
    the matrix for the facility they logged into.
    """
    from apps.tenants.models import Organization

    payload = getattr(request, '_jwt_payload', None) or {}
    org_id = payload.get('org_id')
    if org_id not in (None, '', 0, '0'):
        try:
            return Organization.objects.get(pk=int(org_id))
        except (Organization.DoesNotExist, TypeError, ValueError):
            pass

    tenant = getattr(request, 'tenant', None)
    if tenant is not None:
        return tenant

    user = getattr(request, 'user', None)
    org = getattr(user, 'organization', None)
    if org is not None:
        return org

    raise HttpError(400, 'No facility context for permissions')


PERMISSION_DEFAULTS: dict[str, dict[str, bool]] = {
    User.Role.ADMIN: {
        # Dashboard
        'dashboard': True,
        # Clients
        'clients_view': True,
        'clients_create': True,
        'clients_edit': True,
        'clients_delete': True,
        # Client sub-pages
        'client_overview': True,
        'client_sessions': True,
        'client_notes': True,
        'client_documents': True,
        'client_documents_manage': True,
        'client_documents_archive': True,
        'client_programs': True,
        'client_programs_create': True,
        'client_programs_edit': True,
        'client_programs_delete': True,
        'client_history': True,
        'client_progress': True,
        'client_report': True,
        'client_treatment_plan': True,
        'reports_add_edit': True,
        'reports_delete': True,
        'reports_view_draft': True,
        'reports_view_review': True,
        'reports_view_archived': True,
        'reports_comment': True,
        'client_bip': True,
        # Appointments
        'appointments_create': True,
        'appointments_edit': True,
        # Sessions
        'sessions_view': True,
        'sessions_create': True,
        'sessions_edit': True,
        'sessions_delete': True,
        'session_start': True,
        'sessions_manual_entry': True,
        'sessions_edit_data': True,
        'session_approve': True,
        # Notes
        'notes_view': True,
        'notes_create': True,
        'notes_edit': True,
        'notes_delete': True,
        'note_submit': True,
        'note_approve': True,
        # Activities
        'activities_voice_to_text': False,
        # Review queue
        'review_queue_view': True,
        'training_view': True,
        'training_manage': True,
        'supervision_view': True,
        'supervision_manage': True,
        # Behavior Intervention Plans
        'bip_view': True,
        'bip_create': True,
        'bip_edit': True,
        'bip_activate': True,
        'bip_delete': True,
        # Templates
        'templates_view': True,
        'templates_create': True,
        'templates_edit': True,
        'templates_delete': True,
        # Org programs
        'org_programs_view': True,
        'org_programs_create': True,
        'org_programs_edit': True,
        'org_programs_delete': True,
        # Central library
        'central_library_view': True,
        'central_library_import': True,
        # Exports
        'exports_view': True,
        # Settings
        'settings_view': True,
        'settings_treatment_areas_view': True,
        'settings_treatment_areas_create': True,
        'settings_treatment_areas_edit': True,
        'settings_treatment_areas_delete': True,
        'settings_prompting_templates_view': True,
        'settings_prompting_templates_create': True,
        'settings_prompting_templates_edit': True,
        'settings_prompting_templates_delete': True,
        # 'settings_fading_templates_view': True,
        # 'settings_fading_templates_create': True,
        # 'settings_fading_templates_edit': True,
        # 'settings_fading_templates_delete': True,
        'settings_workflows_view': True,
        'settings_workflows_create': True,
        'settings_workflows_edit': True,
        'settings_workflows_delete': True,
        'settings_tags_view': True,
        'settings_tags_create': True,
        'settings_tags_edit': True,
        'settings_tags_delete': True,
        'settings_statuses_view': True,
        'settings_statuses_create': True,
        'settings_statuses_edit': True,
        'settings_statuses_delete': True,
        'settings_data_fields_view': True,
        'settings_data_fields_create': True,
        'settings_data_fields_edit': True,
        'settings_data_fields_delete': True,
        'settings_abc_categories_view': True,
        'settings_abc_categories_create': True,
        'settings_abc_categories_edit': True,
        'settings_abc_categories_delete': True,
        'settings_program_prototypes_view': True,
        'settings_program_prototypes_create': True,
        'settings_program_prototypes_edit': True,
        'settings_program_prototypes_delete': True,
        # Admin
        'admin_users_view': True,
        'admin_users_edit': True,
        'caregivers_view': True,
        'caregivers_create': True,
        'caregivers_edit': True,
        'caregivers_delete': True,
        'admin_privileges': True,
        'admin_authentication_settings': True,
        'admin_integrations_settings': True,
    },
    User.Role.SUPERVISOR: {
        # Dashboard
        'dashboard': True,  
        # Clients
        'clients_view': True,
        'clients_create': True,
        'clients_edit': True,
        'clients_delete': False,
        # Client sub-pages
        'client_overview': True,
        'client_sessions': True,
        'client_notes': True,
        'client_documents': True,
        'client_documents_manage': True,
        'client_documents_archive': True,
        'client_programs': True,
        'client_programs_create': True,
        'client_programs_edit': True,
        'client_programs_delete': True,
        'client_history': True,
        'client_progress': True,
        'client_report': True,
        'client_treatment_plan': True,
        'reports_add_edit': True,
        'reports_delete': True,
        'reports_view_draft': True,
        'reports_view_review': True,
        'reports_view_archived': True,
        'reports_comment': True,
        'client_bip': True,
        # Appointments
        'appointments_create': True,
        'appointments_edit': True,
        # Sessions
        'sessions_view': True,
        'sessions_create': True,
        'sessions_edit': True,
        'sessions_delete': True,
        'session_start': True,
        'sessions_manual_entry': True,
        'sessions_edit_data': True,
        'session_approve': True,
        # Notes
        'notes_view': True,
        'notes_create': True,
        'notes_edit': True,
        'notes_delete': True,
        'note_submit': True,
        'note_approve': True,
        # Activities
        'activities_voice_to_text': False,
        # Review queue
        'review_queue_view': True,
        'training_view': True,
        'training_manage': True,
        'supervision_view': True,
        'supervision_manage': True,
        # Behavior Intervention Plans
        'bip_view': True,
        'bip_create': True,
        'bip_edit': True,
        'bip_activate': True,
        'bip_delete': False,
        # Templates
        'templates_view': True,
        'templates_create': True,
        'templates_edit': True,
        'templates_delete': True,
        # Org programs
        'org_programs_view': False,
        'org_programs_create': False,
        'org_programs_edit': False,
        'org_programs_delete': False,
        # Central library
        'central_library_view': True,
        'central_library_import': True,
        # Exports
        'exports_view': True,
        # Settings
        'settings_view': False,
        'settings_treatment_areas_view': False,
        'settings_treatment_areas_create': False,
        'settings_treatment_areas_edit': False,
        'settings_treatment_areas_delete': False,
        'settings_prompting_templates_view': False,
        'settings_prompting_templates_create': False,
        'settings_prompting_templates_edit': False,
        'settings_prompting_templates_delete': False,
        # 'settings_fading_templates_view': False,
        # 'settings_fading_templates_create': False,
        # 'settings_fading_templates_edit': False,
        # 'settings_fading_templates_delete': False,
        'settings_workflows_view': False,
        'settings_workflows_create': False,
        'settings_workflows_edit': False,
        'settings_workflows_delete': False,
        'settings_tags_view': False,
        'settings_tags_create': False,
        'settings_tags_edit': False,
        'settings_tags_delete': False,
        'settings_statuses_view': False,
        'settings_statuses_create': False,
        'settings_statuses_edit': False,
        'settings_statuses_delete': False,
        'settings_data_fields_view': False,
        'settings_data_fields_create': False,
        'settings_data_fields_edit': False,
        'settings_data_fields_delete': False,
        'settings_abc_categories_view': False,
        'settings_abc_categories_create': False,
        'settings_abc_categories_edit': False,
        'settings_abc_categories_delete': False,
        'settings_program_prototypes_view': False,
        'settings_program_prototypes_create': False,
        'settings_program_prototypes_edit': False,
        'settings_program_prototypes_delete': False,
        # Admin
        'admin_users_view': True,
        'admin_users_edit': True,
        'caregivers_view': False,
        'caregivers_create': False,
        'caregivers_edit': False,
        'caregivers_delete': False,
        'admin_privileges': True,
        'admin_authentication_settings': True,
        'admin_integrations_settings': True,
    },
    User.Role.STAFF: {
        # Dashboard
        'dashboard': True,
        # Clients
        'clients_view': True,
        'clients_create': False,
        'clients_edit': False,
        'clients_delete': False,
        # Client sub-pages
        'client_overview': True,
        'client_sessions': True,
        'client_notes': True,
        'client_documents': True,
        'client_documents_manage': False,
        'client_documents_archive': False,
        'client_programs': True,
        'client_programs_create': True,
        'client_programs_edit': True,
        'client_programs_delete': False,
        'client_history': True,
        'client_progress': True,
        'client_report': False,
        'client_treatment_plan': False,
        'reports_add_edit': False,
        'reports_delete': False,
        'reports_view_draft': False,
        'reports_view_review': False,
        'reports_view_archived': False,
        'reports_comment': False,
        'client_bip': True,
        # Appointments
        'appointments_create': False,
        'appointments_edit': False,
        # Sessions
        'sessions_view': True,
        'sessions_create': True,
        'sessions_edit': True,
        'sessions_delete': False,
        'session_start': True,
        'sessions_manual_entry': True,
        'sessions_edit_data': False,
        'session_approve': False,
        # Notes
        'notes_view': True,
        'notes_create': True,
        'notes_edit': True,
        'notes_delete': False,
        'note_submit': True,
        'note_approve': False,
        # Activities
        'activities_voice_to_text': False,
        # Review queue
        'review_queue_view': False,
        'training_view': True,
        'training_manage': False,
        'supervision_view': True,
        'supervision_manage': False,
        # Behavior Intervention Plans
        'bip_view': True,
        'bip_create': False,
        'bip_edit': False,
        'bip_activate': False,
        'bip_delete': False,
        # Templates
        'templates_view': False,
        'templates_create': False,
        'templates_edit': False,
        'templates_delete': False,
        # Org programs
        'org_programs_view': False,
        'org_programs_create': False,
        'org_programs_edit': False,
        'org_programs_delete': False,
        # Central library
        'central_library_view': False,
        'central_library_import': False,
        # Exports
        'exports_view': False,
        # Settings
        'settings_view': False,
        'settings_treatment_areas_view': False,
        'settings_treatment_areas_create': False,
        'settings_treatment_areas_edit': False,
        'settings_treatment_areas_delete': False,
        'settings_prompting_templates_view': False,
        'settings_prompting_templates_create': False,
        'settings_prompting_templates_edit': False,
        'settings_prompting_templates_delete': False,
        # 'settings_fading_templates_view': False,
        # 'settings_fading_templates_create': False,
        # 'settings_fading_templates_edit': False,
        # 'settings_fading_templates_delete': False,
        'settings_workflows_view': False,
        'settings_workflows_create': False,
        'settings_workflows_edit': False,
        'settings_workflows_delete': False,
        'settings_tags_view': False,
        'settings_tags_create': False,
        'settings_tags_edit': False,
        'settings_tags_delete': False,
        'settings_statuses_view': False,
        'settings_statuses_create': False,
        'settings_statuses_edit': False,
        'settings_statuses_delete': False,
        'settings_data_fields_view': False,
        'settings_data_fields_create': False,
        'settings_data_fields_edit': False,
        'settings_data_fields_delete': False,
        'settings_abc_categories_view': False,
        'settings_abc_categories_create': False,
        'settings_abc_categories_edit': False,
        'settings_abc_categories_delete': False,
        'settings_program_prototypes_view': False,
        'settings_program_prototypes_create': False,
        'settings_program_prototypes_edit': False,
        'settings_program_prototypes_delete': False,
        # Admin
        'admin_users_view': False,
        'admin_users_edit': False,
        'caregivers_view': False,
        'caregivers_create': False,
        'caregivers_edit': False,
        'caregivers_delete': False,
        'admin_privileges': False,
        'admin_authentication_settings': False,
        'admin_integrations_settings': False,
    },
}

# Organisation-management keys supervisors must retain so they can grant
# access to staff even if an older privileges save turned them off.
_SUPERVISOR_ORG_MANAGEMENT_KEYS = (
    'admin_users_view',
    'admin_users_edit',
    'admin_privileges',
    'admin_authentication_settings',
    'admin_integrations_settings',
)


def get_user_permissions(user: User, organization) -> dict[str, bool]:
    permissions = PERMISSION_DEFAULTS.get(user.role, {}).copy()
    if organization is None:
        return _apply_role_guarantees(user.role, permissions)

    saved = (
        RolePermission.objects
        .filter(organization=organization, role=user.role)
        .values_list('permissions', flat=True)
        .first()
    )
    if isinstance(saved, dict):
        permissions.update({key: bool(value) for key, value in saved.items()})

    return _apply_role_guarantees(user.role, permissions)


def _apply_role_guarantees(role: str, permissions: dict[str, bool]) -> dict[str, bool]:
    """Force always-on permissions that the role must never lose."""
    if role == User.Role.ADMIN:
        for key, value in PERMISSION_DEFAULTS.get(User.Role.ADMIN, {}).items():
            if value:
                permissions[key] = True
    elif role == User.Role.SUPERVISOR:
        for key in _SUPERVISOR_ORG_MANAGEMENT_KEYS:
            permissions[key] = True

    # Sidebar Settings uses settings_view; grant it whenever any settings
    # subsection view permission is enabled.
    if any(
        key.startswith('settings_') and key.endswith('_view') and key != 'settings_view' and value
        for key, value in permissions.items()
    ):
        permissions['settings_view'] = True

    return permissions


SUPERADMIN_DELEGATABLE_PERMISSIONS: dict[str, str] = {
    'manage_knowledge_base': 'Manage Knowledge Base',
    'manage_changelog': 'Manage Changelog',
    'manage_organizations': 'Create / Onboard Organizations',
    'manage_features': 'Manage Features',
    'manage_facility_integrations': 'Manage Facility Integrations',
    'manage_users': 'Manage Users',
    'manage_api_keys': 'Manage API Keys',
    'manage_central_programs': 'Manage Central Programs',
}


def user_has_delegated_superadmin_permission(user: User, permission: str) -> bool:
    if getattr(user, 'role', None) != User.Role.SALES:
        return False
    if permission not in SUPERADMIN_DELEGATABLE_PERMISSIONS:
        return False
    granted = getattr(user, 'superadmin_delegated_permissions', None) or {}
    return bool(granted.get(permission))


def user_has_any_delegated_permission(user: User) -> bool:
    """True if a 'sales' role account has been granted any of
    SUPERADMIN_DELEGATABLE_PERMISSIONS — used to let a platform-side account
    (e.g. a sales-team login) authenticate without belonging to a specific
    organization, the same way a real superuser does (see accounts.api.login
    / _platform_local_auth)."""
    if getattr(user, 'role', None) != User.Role.SALES:
        return False
    granted = getattr(user, 'superadmin_delegated_permissions', None) or {}
    return any(bool(granted.get(key)) for key in SUPERADMIN_DELEGATABLE_PERMISSIONS)


def require_superadmin_or_delegated(request, permission: str) -> None:
    """Allow a real superuser, or a user who was explicitly granted this one
    delegated permission. Never widen this to accept any granted permission
    for any check — callers must pass the specific key they are gating."""
    user = request.user
    if getattr(user, 'is_superuser', False):
        return
    if user_has_delegated_superadmin_permission(user, permission):
        return
    raise HttpError(403, 'Superadmin access required')


def require_superadmin_or_any_delegated(request, permissions: tuple[str, ...]) -> None:
    """Like require_superadmin_or_delegated, but passes if the caller holds
    ANY one of several keys — for an endpoint shared by more than one
    superadmin page (e.g. the organization list read by both the Features
    and Organizations & Facilities pages)."""
    user = request.user
    if getattr(user, 'is_superuser', False):
        return
    if any(user_has_delegated_superadmin_permission(user, permission) for permission in permissions):
        return
    raise HttpError(403, 'Superadmin access required')


def require_not_targeting_sales_unless_superuser(request, role: str | None) -> None:
    """A delegated (non-superuser) 'manage_users' grant may create/edit
    admin/supervisor/staff/reporting/caregiver accounts, but never a 'sales'
    account — letting a delegated sales user onboard or edit other sales
    accounts would be a path to permissions spreading without a real
    superadmin ever approving it. Only a real superuser may touch a 'sales'
    row (create, edit role onto/off of it, deactivate it)."""
    if role != User.Role.SALES:
        return
    if getattr(request.user, 'is_superuser', False):
        return
    raise HttpError(403, 'Only a superadmin may manage a Sales account')


def user_has_permission(user: User, organization, permission: str) -> bool:
    return get_user_permissions(user, organization).get(permission, False)


def require_permission(request, permission: str) -> None:
    organization = resolve_permission_organization(request)
    if not user_has_permission(request.user, organization, permission):
        raise HttpError(403, 'Insufficient permissions')


def require_any_permission(request, permissions: tuple[str, ...]) -> None:
    """Authorize a shared read used by several pages using one effective role map."""
    organization = resolve_permission_organization(request)
    effective = get_user_permissions(request.user, organization)
    if not any(effective.get(permission, False) for permission in permissions):
        raise HttpError(403, 'Insufficient permissions')
