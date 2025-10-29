from setuptools import setup, find_packages

setup(
    name='django-remote-framework',
    version='0.1.0',
    packages=find_packages(),
    include_package_data=True,
    install_requires=[
        'Django',
        'djangorestframework',
        'dj-url-filter',
        'requests',
        'django-cors-headers'
    ],
    author='José Daniel García Suero',
    author_email='104640009+joegsuero@users.noreply.github.com',
    description='Framework for design efficient comunication among microservices',
    long_description=open('README.md').read(),
    long_description_content_type='text/markdown',
    url='https://github.com/joegsuero/django-remote-framework',
    classifiers=[
        'Programming Language :: Python :: 3',
        'License :: OSI Approved :: MIT License',
        'Operating System :: OS Independent',
        'Framework :: Django',
        'Topic :: Software Development :: Microservices Framework',
    ],
    python_requires='>=3.8',
)
