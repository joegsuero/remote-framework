# settings.py

```python
# settings.py
REMOTE_MODEL_BACKEND = 'http'  # o 'protobuf' en el futuro
REMOTE_MODEL_BASE_URL = 'https://api.microservicio.com/v1'
REMOTE_MODEL_TIMEOUT = 30
REMOTE_MODEL_MAX_RETRIES = 3
REMOTE_MODEL_HEADERS = {
    'X-API-Key': 'tu-api-key-aqui',
    'Accept': 'application/json',
}

# Método de autenticación por defecto
REMOTE_MODEL_AUTH_METHOD = 'token'  # 'session', 'token', 'basic', 'jwt', 'oauth2', 'none'

# Configuración específica por método de autenticación
REMOTE_MODEL_AUTH_CONFIG = {
    # Para Token Auth
    'token': 'mi-token-secreto',
    'token_name': 'Token',  # Opcional

    # Para Basic Auth
    'username': 'usuario',
    'password': 'contraseña',

    # Para JWT
    'token': 'jwt-token-here',
    'secret_key': 'clave-secreta-jwt',
    'algorithm': 'HS256',
    'refresh_url': 'https://api.example.com/auth/refresh',

    # Para OAuth2
    'client_id': 'tu-client-id',
    'client_secret': 'tu-client-secret',
    'token_url': 'https://api.example.com/oauth/token',
    'access_token': 'tu-access-token',
    'refresh_token': 'tu-refresh-token',
}

# Configuración por modelo (sobrescribe la configuración global)
REMOTE_MODEL_CONFIG = {
    'mi_app.ProductoRemoto': {
        'backend': 'http',
        'base_url': 'https://api.productos.com/v1',
        'auth_method': 'jwt',
        'auth_config': {
            'token': 'jwt-especifico-para-productos',
            'secret_key': 'clave-productos',
        }
    },
    'mi_app.UsuarioRemoto': {
        'backend': 'http',
        'base_url': 'https://api.usuarios.com/v1',
        'auth_method': 'oauth2',
        'auth_config': {
            'client_id': 'client-usuarios',
            'client_secret': 'secret-usuarios',
            'token_url': 'https://api.usuarios.com/oauth/token',
        }
    }
}
```

```python

from django_remote_model import RemoteModel

class ProductoRemoto(RemoteModel):
    nombre = models.CharField(max_length=100)
    precio = models.DecimalField(max_digits=10, decimal_places=2)
    stock = models.IntegerField()

    class Meta:
        remote_endpoint = 'productos/'  # Opcional

    def __str__(self):
        return self.nombre

# Uso en vistas
def lista_productos(request):
    # Filtros como en Django ORM
    productos = ProductoRemoto.objects.filter(
        precio__lt=100,
        stock__gt=0
    ).order_by('nombre')

    # Paginación
    productos_paginados = productos[0:10]

    return render(request, 'productos.html', {
        'productos': productos_paginados
    })

```

```python

# Ejemplos de uso
from django_remote_model.backends import get_backend

# Backend por defecto (configurado en settings)
backend = get_backend()

# Backend específico
http_backend = get_backend('http')
protobuf_backend = get_backend('protobuf')  # Cuando esté implementado

# Backend con configuración personalizada
custom_backend = get_backend(
    'http',
    base_url='https://api.custom.com/v1',
    headers={'Authorization': 'Bearer token123'},
    timeout=60
)

# Registrar un backend personalizado
from django_remote_model.backends import register_backend
register_backend('mi_backend', '.mi_backend.MiBackendPersonalizado')

```

```python

# Uso con diferentes métodos de autenticación

# 1. Token Auth (simplificado)
backend_token = get_backend(
    'http',
    auth_method='token',
    auth_config={'token': 'mi-token-123'}
)

# 2. Basic Auth
backend_basic = get_backend(
    'http',
    auth_method='basic',
    auth_config={
        'username': 'usuario',
        'password': 'contraseña'
    }
)

# 3. JWT Auth
backend_jwt = get_backend(
    'http',
    auth_method='jwt',
    auth_config={
        'token': 'eyJ0eXAiOiJKV1QiLCJhbGciOiJIUzI1NiJ9...',
        'secret_key': 'mi-clave-secreta',
        'refresh_url': 'https://api.example.com/refresh'
    }
)

# 4. Session Auth (para APIs internas)
backend_session = get_backend(
    'http',
    auth_method='session',
    auth_config={'session_key': request.session.session_key}
)

# 5. OAuth2
backend_oauth = get_backend(
    'http',
    auth_method='oauth2',
    auth_config={
        'client_id': 'client-id',
        'client_secret': 'client-secret',
        'token_url': 'https://api.example.com/oauth/token'
    }
)

# 6. Sin autenticación
backend_none = get_backend(
    'http',
    auth_method='none'
)

# models.py
from django_remote_model import RemoteModel

class ProductoRemoto(RemoteModel):
    nombre = models.CharField(max_length=100)
    precio = models.DecimalField(max_digits=10, decimal_places=2)

    class Meta:
        remote_endpoint = 'productos/'
        # Configuración específica de autenticación para este modelo
        remote_auth_method = 'jwt'
        remote_auth_config = {
            'token': 'token-especifico-productos'
        }

class UsuarioRemoto(RemoteModel):
    username = models.CharField(max_length=150)
    email = models.EmailField()

    class Meta:
        remote_endpoint = 'usuarios/'
        remote_auth_method = 'oauth2'


```
