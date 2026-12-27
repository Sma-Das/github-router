class Ghr < Formula
  include Language::Python::Virtualenv

  desc "Pick the right GitHub login for each repository"
  homepage "https://github.com/Sma-Das/github-router"
  head "https://github.com/Sma-Das/github-router.git", branch: "main"
  license "MIT"

  depends_on "gh"
  depends_on "python@3.13"

  def install
    virtualenv_install_with_resources
  end

  test do
    assert_match "1.0.0", shell_output("#{bin}/ghr --version")
    assert_match "[]", shell_output("GHR_CONFIG=#{testpath}/config.json #{bin}/ghr list")
  end
end
