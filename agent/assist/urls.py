from django.urls import path
from . import views, introduction
from .speech import dictation

urlpatterns = [
    path("chat/messages/<int:pk>/pin/", views.chat_pin),
    path('status/', views.status),
    path('feedback/<uuid:log_id>/', views.answer_feedback),
    path('transcribe/', dictation),
    path('meal-text/', views.meal_text),
    path('goal/', views.goal),
    path('goal/apply/', views.goal_apply),
    path('profile/', views.profile),
    path('measurement/', views.measurement),
    path('chat/', views.chat),
    path('chat/introduction/', introduction.introduction),
    path('chat/introduction/name/', introduction.name),
    path('chat/attachments/<uuid:pk>/', views.chat_attachment),
    path('chat/actions/<uuid:pk>/', views.chat_action),
    path('chat/new/', views.chat_new),
    path('chat/notes/', views.chat_notes),
    path('chat/notes/<int:pk>/', views.chat_note),
    path('chat/summaries/<int:pk>/', views.chat_summary),
    path('chat/search/', views.chat_search),
    path('chat/seen/', views.chat_seen),
    path('chat/inbox/', views.chat_inbox),
    path('tasks/', views.coach_tasks),
    path('tasks/<int:pk>/', views.coach_task),
    path('tasks/<int:pk>/run/', views.coach_task_run),
]
