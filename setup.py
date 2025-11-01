import setuptools

with open("README.md", "r", encoding="utf-8") as fh:
    long_description = fh.read()

INSTALL_REQUIRES = [
    'requests>=2.25.1',
    'Django>=3.2',
]

SERVER_REQUIRES = [
    'djangorestframework>=3.12.0',
    'dj-url-filter==0.4.4'
]

TEST_REQUIRES = [
    'pytest>=7.0',
    'pytest-django>=4.5.2',
    'pytest-cov>=3.0',
    'responses>=0.18.0',
    'coverage',
]


setuptools.setup(
    name="django-remote-framework",
    version="1.0.0",
    author="José Daniel García Suero",
    description="ORM-like framework for integrating remote APIs into Django models.",
    long_description=long_description,
    long_description_content_type="text/markdown",
    url="https://github.com/joegsuero/django-remote-framework",
    license="MIT",

    packages=setuptools.find_packages(include=['remote_framework']),

    install_requires=INSTALL_REQUIRES,

    extras_require={
        # Para desarrolladores que usan el Mixin del lado del servidor
        "server": SERVER_REQUIRES,
        # Para CI/CD y desarrollo (tests, cobertura, etc.)
        "dev": SERVER_REQUIRES + TEST_REQUIRES,
        "test": TEST_REQUIRES,
    },

    classifiers=[
        "Programming Language :: Python :: 3",
        "License :: OSI Approved :: MIT License",
        "Operating System :: OS Independent",
        "Framework :: Django",
        "Framework :: Django :: 3.2",
        "Framework :: Django :: 4.0",
        "Topic :: Software Development :: Libraries :: Application Frameworks",
    ],

    python_requires='>=3.7',
)
