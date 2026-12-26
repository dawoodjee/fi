app_name = "fi"
app_title = "Fi"
app_publisher = "Adam Dawoodjee"
app_description = "Fi — receipt & invoice capture backend (mobile sync, AI/MCP extraction staging)"
app_email = "adam.dawoodjee@gmail.com"
app_license = "mit"
app_logo_url = "/assets/fi/logo.svg"

website_context = {
	"favicon": "/assets/fi/logo.svg",
	"splash_image": "/assets/fi/logo.svg",
}

after_install = "fi.setup.apply_branding"
after_migrate = "fi.setup.apply_branding"

add_to_apps_screen = [
	{
		"name": "fi",
		"logo": "/assets/fi/logo.svg",
		"title": "Fi",
		"route": "/app/fi-receipt",
	}
]
