from django.urls import re_path

from products.tasks.backend.presentation.agent_egress_github_ingress import READ_PATH
from products.tasks.backend.presentation.views.agent_egress_github import AgentEgressGitHubViewSet

urlpatterns = [re_path(rf"^{READ_PATH}$", AgentEgressGitHubViewSet.as_view({"post": "create"}))]
