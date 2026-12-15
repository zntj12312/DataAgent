"""Keep thread retention restricted to the trusted business-service identity."""

import re

from deerflow.authz.provider import AuthzDecision, AuthzRequest
from deerflow.authz.rbac import RbacAuthorizationProvider


class RetentionAuthorization(RbacAuthorizationProvider):
    def authorize(self, request: AuthzRequest) -> AuthzDecision:
        # Gateway uses its default role for internal identities. Restrict the
        # one maintenance permission using the authenticated principal as well.
        if request.resource == 'route' and request.target == 'threads:delete':
            principal = request.principal
            if not principal.is_internal or not re.fullmatch(r'fastapi-[a-f0-9]{32}', principal.user_id or ''):
                return AuthzDecision(allow=False, policy_id='dataagent:retention-denied')
        return super().authorize(request)
