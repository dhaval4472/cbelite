from django.urls import path

from transactions import views

urlpatterns = [
    path('', views.task_template_list, name='task_template_list'),
    path('add/', views.task_template_edit, name='task_template_add'),
    path('<int:pk>/edit/', views.task_template_edit, name='task_template_edit'),
    path('<int:pk>/items/add/', views.task_template_item_save, name='task_template_item_add'),
    path(
        '<int:pk>/items/<int:item_pk>/delete/',
        views.task_template_item_delete, name='task_template_item_delete',
    ),
    path(
        '<int:pk>/items/<int:item_pk>/move/<str:direction>/',
        views.task_template_item_move, name='task_template_item_move',
    ),
]
